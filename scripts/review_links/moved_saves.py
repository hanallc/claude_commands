"""Save a form that nate opened before its record family moved to the List."""
from __future__ import annotations

import hashlib
from enum import Enum, auto
from pathlib import Path

from scripts.lib import conf
from scripts.production import investigation, list_records, staff, the_list
from scripts.review_links import change_page, family_routes, item_links, list_page, new_item_dialog
from scripts.review_links import review_actions, review_page, review_submissions


class StoredRecord(Enum):
    WITHOUT_ITEM = auto()


def is_moved(key: str) -> bool:
    return family_routes.is_moved(key.removeprefix(new_item_dialog.KEY_PREFIX))


def destination(key: str) -> list_records.ScannedListRow | StoredRecord:
    """Use the map from the stop even when the Review snapshot still shows the old card."""
    from scripts.production import family_move, obsolete_records

    family = family_routes.family_of(key)
    if family is not None and family_move.plan_path(family).is_file():
        plan = family_move.read_plan(family)
        for row in plan.records:
            if row["key"] == key:
                if row["item"] == family_move.STORED:
                    return StoredRecord.WITHOUT_ITEM
                return list_records.ScannedListRow(plan.keeper, list_records.load(plan.keeper, row["item"]))
    # A link can also name the submission or an item that predates the map.
    return obsolete_records.old_records().targets.get(key, StoredRecord.WITHOUT_ITEM)


def studio_url(row: list_records.ScannedListRow) -> str:
    item = row.item
    return item_links.ItemLinkTarget(row.keeper, item.number, item.title, item.state is list_records.ItemState.CLOSED).studio_url()


def task_draft(request: str) -> str:
    return "r6-" + hashlib.sha256(request.encode()).hexdigest()[:32]


def save(cache: review_page.ReviewSnapshotCache, status: change_page.DeliveryStatus,
         key: str, request: str, button: str, words: str) -> str:
    """Keep the old link and the action with the words. Return the Studio address."""
    url = save_message(status, key, request, button, words)
    cache.invalidate()
    return url


def save_stored_message(root: Path, key: str, request: str, button: str, words: str) -> str:
    return save_message(change_page.DeliveryStatus(root), key, request, button, words)


def save_message(status: change_page.DeliveryStatus, key: str, request: str, button: str, words: str) -> str:
    message = f"nate: {button}\n{review_page.card_url(key)}" + (f"\n{words}" if words else "")
    row = destination(key)
    if isinstance(row, StoredRecord):
        return file_task(status, request, message)
    keeper, item = row.keeper, row.item
    recipient = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    notice = the_list.save_feedback(keeper, item.id, list_records.PageFeedback(
        request, message, action="moved-form", recipient=recipient, origin=list_records.PageNoticeOrigin.STUDIO))
    if notice.state != "sent":
        list_page.deliver(review_actions.StudioNoticeDelivery(keeper, item.id, request, status))
    return studio_url(row)


def file_task(status: change_page.DeliveryStatus, request: str, message: str) -> str:
    """Use the same New item draft on every send of this request."""
    members = staff.snapshot()
    producer = review_submissions.list_producer(conf.read_or_repository("console"), members)
    if not isinstance(producer, staff.StaffRow):
        raise OSError("The List owner is unavailable.")
    task = new_item_dialog.NewItemRequest(task_draft(request), "task", producer.id, message, new_item_dialog.NoEvidence(),
                                         page="studio", page_recipient=new_item_dialog.PageRecipient.LIST_OWNER)
    with investigation.file_for_list(investigation.InvestigationPurpose.TASK):
        saved = review_submissions.submit(task, members=members, initial_delivery=review_submissions.InitialDelivery())
    review_actions.ensure_submission_list_item(saved.address)
    receipt = review_actions.submission_list_receipt(saved, members)
    url = receipt.get("list_url")
    if not isinstance(url, str):
        raise OSError("The new item has no List address.")
    delivery = review_actions.prepare_submission_delivery(saved, message, status, members=members)
    change_page.deliver(delivery, status)
    return url
