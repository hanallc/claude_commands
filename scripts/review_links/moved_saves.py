"""Save a form that nate opened before its record family moved to the List."""
from __future__ import annotations

import hashlib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum, auto
from pathlib import Path
from urllib.parse import urlencode

from scripts.lib import conf
from scripts.production import investigation, list_exchange, list_records, staff, the_list, update_registration
from scripts.review_links import change_page, family_routes, item_links, list_page, new_item_dialog, page_frame
from scripts.review_links import list_question_delivery, review_actions, review_items, review_page, review_submissions, send_hold


class StoredRecord(Enum):
    WITHOUT_ITEM = auto()


class Action(Enum):
    ORIGINAL = auto()
    ORDINARY = auto()
    MESSAGE = auto()


@dataclass(frozen=True)
class Decision:
    action: Action
    receipt: send_hold.Receipt


type Deliver = Callable[[review_actions.ListFeedbackDelivery], object]


def deliver_direct(delivery: review_actions.ListFeedbackDelivery) -> None:
    list_page.deliver(delivery)


def _family_key(key: str) -> str:
    name = key.removeprefix(new_item_dialog.KEY_PREFIX)
    if name.startswith("bug/"):
        return "investigation/" + name.removeprefix("bug/")
    return name


def is_moved(key: str) -> bool:
    return family_routes.is_moved(_family_key(key))


@dataclass(frozen=True)
class ChangeTargets:
    planned: family_routes.PlannedChanges
    rows: tuple[list_records.ScannedListRow, ...]

    def current(self, key: str) -> list_records.ScannedListRow | StoredRecord:
        from scripts.production import family_move

        holders = [row for row in self.rows if key in row.item.reviews]
        if holders:
            return item_links.select_old_item(frozenset({key}), holders)
        planned = self.planned.get(key)
        if not planned or planned[1] == family_move.STORED:
            return StoredRecord.WITHOUT_ITEM
        keeper = staff.StaffId(planned[0])
        return list_records.ScannedListRow(keeper, list_records.load(keeper, planned[1]))


_request_targets = ContextVar[dict[str, ChangeTargets]]("change_targets")


@contextmanager
def shared_change_targets() -> Generator[None]:
    """Use the same item for the receipt check and the save of one form."""
    token = _request_targets.set({})
    try:
        yield
    finally:
        _request_targets.reset(token)


def _change_records(key: str) -> ChangeTargets:
    targets = _request_targets.get({})
    if key not in targets:
        targets[key] = ChangeTargets(family_routes.change_items(), list_records.scan_list_records(require_root=True))
    return targets[key]


def _change_target(key: str) -> list_records.ScannedListRow | StoredRecord:
    return _change_records(key).current(key)


def destination(key: str) -> list_records.ScannedListRow | StoredRecord:
    """Use the map from the stop even when the Review snapshot still shows the old card."""
    from scripts.production import family_move, list_settings, obsolete_records

    family = family_routes.family_of(_family_key(key))
    if family is list_settings.Family.CHANGES:
        return _change_target(key)
    if family is not None and family_move.plan_path(family).is_file():
        plan = family_move.read_plan(family)
        for row in plan.records:
            if row["key"] == key and row["item"] != family_move.STORED:
                return list_records.ScannedListRow(plan.keeper, list_records.load(plan.keeper, row["item"]))
        known = obsolete_records.old_records()
        if key.startswith(new_item_dialog.KEY_PREFIX) and (source := known.sources.get(key)):
            for row in plan.records:
                if row["path"] == str(source.path) and row["item"] != family_move.STORED:
                    return list_records.ScannedListRow(plan.keeper, list_records.load(plan.keeper, row["item"]))
    else:
        known = obsolete_records.old_records()
    return known.targets.get(key, StoredRecord.WITHOUT_ITEM)


def stored_efficiency(key: str) -> bool:
    from scripts.production import family_move, list_settings

    family = list_settings.Family.EFFICIENCY
    if not key.startswith("efficiency/") or not is_moved(key) or not family_move.plan_path(family).is_file():
        return False
    return any(row["key"] == key and row["item"] == family_move.STORED for row in family_move.read_plan(family).records)


def item_names(key: str) -> frozenset[str]:
    """Return the names that a Studio form of the moved record uses. An unread item is an error of the save, not of its name."""
    try:
        row = destination(key)
    except (OSError, ValueError, conf.Unusable):
        return frozenset()
    return frozenset((row.item.id, f"{row.keeper}/{row.item.id}")) if isinstance(row, list_records.ScannedListRow) else frozenset()


def link(key: str, snapshot: review_page.ReviewSnapshot) -> str:
    if url := item_links.change_link(key):
        return url
    if is_moved(key):
        row = destination(key)
        if isinstance(row, list_records.ScannedListRow):
            return studio_url(row)
        if stored_efficiency(key):
            return page_frame.STUDIO_PAGE_PATH + "#" + urlencode({"stored-question": key})
    return snapshot.saved_item_url(key)


def studio_url(row: list_records.ScannedListRow) -> str:
    return item_links.row_target(row).studio_url()


def question_draft(request: str) -> str:
    return "r6-" + hashlib.sha256(request.encode()).hexdigest()[:32]


def save(cache: review_page.ReviewSnapshotCache, status: change_page.DeliveryStatus,
         key: str, request: str, button: str, words: str, *, deliver: Deliver = deliver_direct) -> str:
    """Keep the old link and the action with the words. Return the Studio address."""
    url = save_message(status, key, request, button, words, deliver=deliver)
    cache.invalidate()
    return url


def save_stored_message(root: Path, key: str, request: str, button: str, words: str) -> str:
    return save_message(change_page.DeliveryStatus(root), key, request, button, words)


def save_message(status: change_page.DeliveryStatus, key: str, request: str, button: str, words: str, *,
                 deliver: Deliver = deliver_direct) -> str:
    from scripts.production import list_settings

    message = f"nate: {button}\n{review_page.card_url(key)}" + (f"\n{words}" if words else "")
    if family_routes.family_of(key.removeprefix(new_item_dialog.KEY_PREFIX)) is list_settings.Family.CHANGES:
        targets = _change_records(key)
        receipt = list_records.PageRequest(request, "moved-form", message)
        for row in targets.rows:
            if isinstance(the_list.previous_page_request(row.item, receipt), list_records.PageFeedback):
                break
        else:
            row = targets.current(key)
    else:
        row = destination(key)
    if isinstance(row, StoredRecord):
        return file_question(status, key, request, message)
    keeper, item = row.keeper, row.item
    recipient = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    notice = the_list.save_feedback(keeper, item.id, list_records.PageFeedback(
        request, message, action="moved-form", recipient=recipient, origin=list_records.PageNoticeOrigin.STUDIO))
    if notice.state != "sent":
        _ = deliver(review_actions.StudioNoticeDelivery(keeper, item.id, request, status))
    return studio_url(row)


def record_owner(root: Path, key: str, members: staff.StaffSnapshot) -> staff.StaffId:
    from scripts.production import obsolete_records

    source = obsolete_records.old_records().sources.get(key)
    if source is not None:
        if source.kind == "question":
            return update_registration.read_question_record(source.path).owner
        if source.kind == "investigation":
            return investigation.review_owner(source.path)
    if key.startswith(new_item_dialog.KEY_PREFIX) and key.count("/") > 2:
        with review_submissions.scoped_submission(new_item_dialog.read_submission_key(key), members=members) as located:
            return located.destination.owner
    try:
        return review_items.read_reply_target(root, key, members).owner
    except review_items.ReviewRecordMissing:
        return staff.StaffId("")


def file_question(status: change_page.DeliveryStatus, key: str, request: str, message: str) -> str:
    """Use the same Question draft on every send of this request."""
    members = staff.snapshot()
    owner = record_owner(status.root, key, members)
    question = new_item_dialog.NewItemRequest(
        question_draft(request), new_item_dialog.SubmissionKind.QUESTION, owner, message,
        new_item_dialog.NoEvidence(), page="studio", page_recipient=new_item_dialog.PageRecipient.SELECTED)
    # Keep the full form when the button and link take it past the dialog limit.
    limits = new_item_dialog.read_new_item_limits()
    saved = review_submissions.submit(question,
                                      limits=replace(limits, words_chars=max(limits.words_chars, len(message))),
                                      initial_delivery=review_submissions.MovedQuestionDelivery())
    members = staff.snapshot()
    review_actions.ensure_submission_list_item(saved.address)
    receipt = review_actions.submission_list_receipt(saved, members)
    url = receipt.get("list_url")
    if not isinstance(url, str):
        raise OSError("The new item has no List address.")
    delivery = review_actions.prepare_submission_delivery(saved, message, status, members=members)
    change_page.deliver(delivery, status)
    return url


def resume_original(status: change_page.DeliveryStatus, key: str, attempt: str, deliver: Deliver, *,
                    request: str = "") -> None:
    """Use the original delivery key even when the answer closed the conversation."""
    row = destination(key)
    requests = {"review/" + attempt} | ({list_question_delivery.work_request(key, request)} if request else set[str]())
    if isinstance(row, list_records.ScannedListRow) and row.item.conversation is not None:
        for message in row.item.conversation.messages:
            if message.request not in requests:
                continue
            if message.action is list_exchange.ConversationAction.ASK:
                change_page.deliver(list_question_delivery.claim_saved_question(row.keeper, row.item, message, status), status)
            elif message.intent is not None:
                _ = deliver(review_actions.StudioNoticeDelivery(row.keeper, row.item.id, message.intent.key, status))
            return
    change_page.recover_pending(status)
