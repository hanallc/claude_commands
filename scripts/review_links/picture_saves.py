"""Join each numbered picture to its words after the server saves the words."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlsplit

from scripts.build_queue import admission_wire, kill_action
from scripts.production import list_destination, list_records, producer_map, staff, the_list
from scripts.review_links import (
    change_page, image_store, images, list_page, new_item_dialog, review_actions, review_items, review_submissions, send_hold,
)

# Serialize uploads for one hold without blocking word saves during image validation.
_locks = tuple(threading.Lock() for _ in range(64))


class InvalidPicture(ValueError):
    """The picture number is outside the count on the words request."""


def _destination(root: Path, path: str, fields: dict[str, str], reply: dict[str, object]) -> send_hold.PictureDestination:
    if isinstance(submission := reply.get("picture_submission"), str):
        return send_hold.FiledSubmission(kind="submission", submission=submission)
    if path == kill_action.PATH and re.fullmatch("[0-9a-f]{64}", reference := fields["reference"]):
        record = root / ".review-link-build-kill" / f"{reference}.json"
        action = admission_wire.parse_record(record.read_text(), kill_action.SavedKillAction)
        if action.run.reference == reference and action.result.get("kill_number", 0) == int(fields["kill_number"]) + 1:
            return send_hold.KillPicture(kind="kill", reference=reference, recipient=action.recipient)
    if path == images.PAGE_PATH:
        image = fields["image"]
        if fields.get("action") == "question":
            question = reply.get("picture_question")
            if not isinstance(question, str):
                question = images.saved_question_id(root, image, fields["feedback"].strip())
            return send_hold.QuestionPicture(kind="question", image=image, question=question)
        if isinstance(answer := reply.get("picture_answer"), str):
            return send_hold.AnswerPicture(kind="answer", image=image, answer=answer)
    if row := fields.get("row"):
        if (fields.get("outcome") == "question"
                and (question := _question(row, lambda: _review_place(root, row), fields.get("feedback", "")))):
            return send_hold.ReviewPicture(kind="review", row=row, question=question)
        return send_hold.ReviewPicture(kind="review", row=row)
    if isinstance(address := reply.get("list_key"), str):
        keeper, _, item = address.partition("/")
    else:
        keeper, item = fields.get("keeper", ""), fields.get("id", "")
    if keeper and item:
        if (fields.get("action") == "question"
                and (question := _question(f"{keeper}/{item}", lambda: list_destination.ListDestination(
                    staff.StaffId(keeper), int(item.removeprefix("L"))), fields.get("words", "")))):
            return send_hold.ListPicture(kind="list", keeper=keeper, item=item, question=question)
        return send_hold.ListPicture(kind="list", keeper=keeper, item=item)
    raise ValueError("Unknown picture destination.")


def _question(name: str, find: Callable[[], list_destination.ListDestination | review_items.ReviewItem], words: str) -> str:
    """Name the question that these words saved, so that the item shows the picture with it. A fault keeps the destination."""
    try:
        place = find()
        if not isinstance(place, list_destination.ListDestination):
            return ""
        return the_list.latest_question_id(list_records.load(place.keeper, f"L{place.number}"), words)
    except (OSError, ValueError, KeyError, RuntimeError, staff.StaffRefused) as error:
        print(f"Studio picture question fault for {name}: {error}", file=sys.stderr)
        return ""


def _review_place(root: Path, row: str) -> list_destination.ListDestination | review_items.ReviewItem:
    destination = the_list.review_fallback_destination(row)
    if not isinstance(destination, list_destination.ListDestination):
        item = review_items.read_reply_target(root, row, staff.snapshot())
        destination = review_actions.review_destination(item)
        if not isinstance(destination, list_destination.ListDestination):
            return item
    return destination


def batch(root: Path, count: str, saved: send_hold.PendingFile, response: send_hold.HeldResponse) -> send_hold.PictureBatch:
    """Keep the destination and count after the browser confirms the words."""
    path = urlsplit(saved["path"]).path
    number = 0
    try:
        number = int(count)
        body = base64.b64decode(saved["body"])
        fields = {} if body.lstrip().startswith(b"{") else dict(parse_qsl(body.decode()))
        reply: dict[str, object] = cast(dict[str, object], json.loads(response.body)) if response.body.startswith(b"{") else {}
        target = _destination(root, path, fields, reply)
    except (OSError, ValueError, KeyError, TypeError, RecursionError, RuntimeError) as error:
        print(f"Studio picture destination fault for {path}: {error}", file=sys.stderr)
        return send_hold.PictureBatch(count=number, target=send_hold.UnknownDestination(kind="unknown", path=path), results={})
    pictures = send_hold.PictureBatch(count=number, target=target, results={})
    if target["kind"] == "submission" and number > 0:
        key = send_hold.replay_header(saved, send_hold.PAGE_COPY_HEADER)
        if key and body.lstrip().startswith(b"{"):
            request = cast(dict[str, object], json.loads(body))
            draft = request.get("request_id")
            if isinstance(draft, str) and new_item_dialog.capture_key_matches_draft(key, draft):
                pictures["page_copy_key"] = key
    return pictures


def _send(recipient: staff.StaffId, label: str, key: str, line: str) -> None:
    delivery = change_page.send_to_staff(recipient, change_page.SENDER, f"{label}\n{line}", key=key)
    if isinstance(delivery, change_page.FailedDelivery):
        raise OSError("Studio could not deliver the picture.")


@dataclass(frozen=True)
class _ItemPlace:
    """The List item that has the words of a picture."""

    keeper: staff.StaffId
    item: str


@dataclass(frozen=True)
class _StaffPlace:
    """The person who has the words of a picture outside the List."""

    owner: staff.StaffId
    label: str


def _item_place(destination: list_destination.ListDestination) -> _ItemPlace:
    return _ItemPlace(destination.keeper, f"L{destination.number}")


def _submission_places(target: send_hold.FiledSubmission) -> tuple[_StaffPlace, _ItemPlace | the_list.NextNumber]:
    """Return the recipient of a New item and its List item, if it has one."""
    scoped = new_item_dialog.read_submission_key(target["submission"])
    with review_submissions.scoped_submission(scoped) as located:
        recipient = _StaffPlace(located.destination.owner, scoped.item_id)
        saved = located.saved()
    place = the_list.review_reservation(review_submissions.list_filing_reservation(saved))
    return recipient, _item_place(place) if isinstance(place, list_destination.ListDestination) else place


def _place(root: Path, target: send_hold.ListPicture | send_hold.ReviewPicture | send_hold.KillPicture) -> _ItemPlace | _StaffPlace:
    if target["kind"] == "kill":
        return _StaffPlace(staff.StaffId(target["recipient"]), "Builds Kill " + target["reference"])
    if target["kind"] == "list":
        return _ItemPlace(staff.StaffId(target["keeper"]), target["item"])
    place = _review_place(root, target["row"])
    if isinstance(place, list_destination.ListDestination):
        return _item_place(place)
    return _StaffPlace(place.owner, target["row"])


def alert_owner(root: Path, target: send_hold.PictureDestination) -> tuple[staff.StaffId | producer_map.NoRow, str]:
    """Name the person who gets the alert for a missing picture, and the item.

    A missing or damaged record has no owner. A Review picture also has no owner when the scan of the List is
    incomplete, because one damaged row must not stop the alert. Another read fault goes to the caller,
    which tries again.
    """
    label = "none"
    try:
        match target["kind"]:
            case "unknown":
                return producer_map.NO_ROW, target["path"]
            case "question" | "answer":
                label = target["image"]
                record = image_store.read_record(image_store.images_root(root) / target["image"])
                place = _StaffPlace(staff.StaffId(record["owner"]), label)
            case "submission":
                label = target["submission"]
                recipient, item = _submission_places(target)
                place = item if isinstance(item, _ItemPlace) else recipient
            case "review":
                label = target["row"]
                place = _place(root, target)
            case "list" | "kill":
                place = _place(root, target)
                label = place.item if isinstance(place, _ItemPlace) else place.label
        if isinstance(place, _StaffPlace):
            return place.owner, place.label
        listed = list_records.load(place.keeper, place.item)
        return listed.producer, f"{place.item} {listed.title}"
    except (FileNotFoundError, list_records.IncompleteListScan, ValueError, KeyError, RuntimeError) as error:
        print(f"Studio picture alert: no owner for {label}: {error}", file=sys.stderr)
        return producer_map.NO_ROW, label


def _notice(root: Path, target: send_hold.PictureDestination, key: str, line: str, *, failed: bool) -> None:
    if target["kind"] == "question":
        record = images.attach_question_picture(root, target["image"], target["question"], key, line)
        if (label := record.get("list_item")) is not None:
            keeper = images.linked_image_keeper(record, label)
            if any(saved.question_id == target["question"] for saved in list_records.load(keeper, label).questions):
                _list_notice(keeper, label, key, line, question=target["question"], receiver=staff.StaffId(record["owner"]))
                return
        _send(staff.StaffId(record["owner"]), target["image"] + "/" + target["question"], key, line)
        return
    if target["kind"] == "answer":
        for recipient in images.attach_answer_picture(root, target["image"], target["answer"], line):
            _send(recipient, target["image"], key, line)
        return
    if target["kind"] == "unknown":
        # A repeat cannot find a destination. The picture stays saved, and the log gives its place.
        print(f"Studio picture fault: no destination for {target['path']}. {line}", file=sys.stderr)
        return
    question = ""
    if target["kind"] == "submission":
        recipient, item = _submission_places(target)
        # The item shows no picture that failed, so its log names the picture and the reason.
        place = item if failed and isinstance(item, _ItemPlace) else recipient
    else:
        place = _place(root, target)
        if target["kind"] != "kill":
            question = target.get("question", "")
    if isinstance(place, _ItemPlace):
        _list_notice(place.keeper, place.item, key, line, question=question)
    else:
        _send(place.owner, place.label, key, line)


def _list_notice(owner: staff.StaffId, label: str, key: str, line: str, *, question: str = "",
                 receiver: staff.StaffId | None = None) -> None:
    """Send the picture line to the producer, and to the person who got the words of the question."""
    item = list_records.load(owner, label)
    asked = tuple(saved.recipient_id(owner) for saved in item.questions if saved.question_id == question)
    subject = the_list.question_picture_label(label, question) if question else label
    feedback = list_records.PageFeedback(key, f"{subject}\n{line}", action="action-words", recipient=receiver or item.producer,
                                         additional_recipients=() if receiver else asked)
    if the_list.save_feedback(owner, label, feedback).state != "sent":
        list_page.deliver(review_actions.ListFeedbackDelivery(owner, label, key))


def receive(root: Path, holds: send_hold.Holds, hold: str, number: str, name: str,
            media_type: str, data: bytes, *, picture_arrived: Callable[[str], None], no_copy: bool,
            too_large: bool = False) -> dict[str, str]:
    if not send_hold.valid_hold_id(hold) or not re.fullmatch("[1-9][0-9]*", number):
        raise InvalidPicture("Invalid picture address.")
    with _locks[int(hold, 16) % len(_locks)]:
        saved = holds.pictures(hold)
        if len(number) > len(str(saved["count"])) or (index := int(number)) > saved["count"]:
            raise InvalidPicture("The picture does not belong to this send.")
        result = saved["results"].get(number)
        if result is None:
            result = _store(saved, index, name, media_type, data, too_large)
            # A retry must repeat the change to the item until the first receipt reaches disk.
            with holds.picture_receipt_turn(hold, saved) as current:
                target = current["target"]
                if index == current["count"] and "page_copy_key" in current and target["kind"] == "submission":
                    if result["result"] == "stored":
                        picture_arrived(current["page_copy_key"])
                    elif no_copy and not data and not too_large:
                        holds.missing_copy(current["page_copy_key"], target["submission"])
                holds.record_picture(hold, number, {**result, "notice": "pending"})
        elif "notice" not in result:
            return result
        else:
            result = dict(result)
            del result["notice"]
        detail = result["path"] if result["result"] == "stored" else result["reason"]
        line = f"Picture {number} ({result['name']}) {detail}"
        key = hashlib.sha256(f"{hold}/{number}".encode()).hexdigest()[:32]
        _notice(root, saved["target"], key, line, failed=result["result"] != "stored")
        holds.record_picture(hold, number, result)
        return result


def _store(saved: send_hold.PictureBatch, index: int, name: str, media_type: str, data: bytes,
           too_large: bool) -> dict[str, str]:
    name = " ".join(name.splitlines()) or f"Picture {index}"
    limits = new_item_dialog.read_new_item_limits()
    target = saved["target"]
    try:
        if not data and not too_large:
            raise review_submissions.SubmissionError("The browser could not read the picture.")
        if too_large:
            raise review_submissions.SubmissionError(f"The picture exceeds {limits.image_bytes} bytes.")
        used = sum(int(row.get("bytes", "0")) for row in saved["results"].values())
        if index > limits.images or used + len(data) > limits.total_image_bytes:
            raise review_submissions.SubmissionError("The pictures exceed the attachment limits.")
        path = review_submissions.save_picture_bytes(media_type, data)
        if target["kind"] == "submission":
            scoped = new_item_dialog.read_submission_key(target["submission"])
            review_submissions.attach_picture(scoped, index, path)
        return {"result": "stored", "name": name, "path": str(path), "bytes": str(len(data))}
    except review_submissions.SubmissionError as error:
        reason = " ".join(str(error).splitlines())
        return {"result": "unreadable", "name": name, "reason": reason}
