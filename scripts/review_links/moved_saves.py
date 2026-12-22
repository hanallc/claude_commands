"""Save a form that nate opened before its record family moved to the List."""
from __future__ import annotations

import hashlib
from urllib.parse import parse_qs, urlsplit

from scripts.lib import conf
from scripts.production import list_records, staff, the_list
from scripts.review_links import change_page, item_links, list_page, new_item_dialog, review_actions, review_page, review_submissions


def save(cache: review_page.ReviewSnapshotCache, status: change_page.DeliveryStatus,
         key: str, request: str, button: str, words: str) -> str:
    """Keep the old link and the action with the words. Return the Studio address."""
    message = f"nate: {button}\n{review_page.card_url(key)}" + (f"\n{words}" if words else "")
    address = cache.get().saved_item_url(key)
    target = parse_qs(urlsplit(address).fragment).get("item")
    if not target:
        return file_task(cache, status, request, message)
    owner, identity = target[0].rsplit("/", 1)
    keeper = staff.StaffId(owner)
    item = list_records.load(keeper, identity)
    recipient = item.producer if isinstance(item.owner, list_records.UnassignedOwner) else item.owner
    notice = the_list.save_feedback(keeper, identity, list_records.PageFeedback(
        request, message, action="moved-form", recipient=recipient, origin=list_records.PageNoticeOrigin.STUDIO))
    if notice.state == "pending":
        list_page.deliver(review_actions.StudioNoticeDelivery(keeper, identity, request, status))
    return item_links.ItemLinkTarget(keeper, item.number, item.title, item.state is list_records.ItemState.CLOSED).studio_url()


def file_task(cache: review_page.ReviewSnapshotCache, status: change_page.DeliveryStatus,
              request: str, message: str) -> str:
    """Use the same New item draft on every send of this request."""
    draft = "r6-" + hashlib.sha256(request.encode()).hexdigest()[:32]
    producer = review_submissions.list_producer(conf.read_or_repository("console"), staff.snapshot())
    if not isinstance(producer, staff.StaffRow):
        raise OSError("The List owner is unavailable.")
    task = new_item_dialog.NewItemRequest(draft, "task", producer.id, message, new_item_dialog.NoEvidence(),
                                          page="studio", page_recipient=new_item_dialog.PageRecipient.LIST_OWNER)
    created = cache.create_submission(task, initial_delivery=review_submissions.InitialDelivery())
    receipt = review_actions.submission_list_receipt(created.saved, created.members)
    url = receipt.get("list_url")
    if not isinstance(url, str):
        raise OSError("The new item has no List address.")
    delivery = review_actions.prepare_submission_delivery(created.saved, message, status, members=created.members)
    change_page.deliver(delivery, status)
    return url
