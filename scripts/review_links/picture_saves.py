"""Join each numbered picture to its words after the server saves the words."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, urlsplit

from scripts.build_queue import admission_wire, kill_action
from scripts.production import list_destination, list_records, staff, the_list
from scripts.review_links import (
    change_page, images, list_page, new_item_dialog, review_actions, review_items, review_submissions, send_hold,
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
        target = send_hold.UnknownDestination(kind="unknown", path=path)
    return send_hold.PictureBatch(count=number, target=target, results={})


def _send(recipient: staff.StaffId, label: str, key: str, line: str) -> None:
    delivery = change_page.send_to_staff(recipient, change_page.SENDER, f"{label}\n{line}", key=key)
    if isinstance(delivery, change_page.FailedDelivery):
        raise OSError("Studio could not deliver the picture.")


def _notice(root: Path, target: send_hold.PictureDestination, key: str, line: str, *, failed: bool) -> None:
    if target["kind"] == "submission":
        scoped = new_item_dialog.read_submission_key(target["submission"])
        with review_submissions.scoped_submission(scoped) as located:
            recipient = located.destination.owner
            saved = located.saved()
        place = the_list.review_reservation(review_submissions.list_filing_reservation(saved))
        if failed and isinstance(place, list_destination.ListDestination):
            # The item shows no picture, so its log names the picture and the reason.
            _list_notice(place.keeper, f"L{place.number}", key, line)
        else:
            _send(recipient, scoped.item_id, key, line)
        return
    if target["kind"] == "kill":
        _send(staff.StaffId(target["recipient"]), "Builds Kill " + target["reference"], key, line)
        return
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
    if target["kind"] == "review":
        place = _review_place(root, target["row"])
        if not isinstance(place, list_destination.ListDestination):
            _send(place.owner, target["row"], key, line)
            return
        owner, label = place.keeper, f"L{place.number}"
    else:
        owner, label = staff.StaffId(target["keeper"]), target["item"]
    _list_notice(owner, label, key, line, question=target.get("question", ""))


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
            media_type: str, data: bytes, *, too_large: bool = False) -> dict[str, str]:
    if not send_hold.valid_hold_id(hold) or not re.fullmatch("[1-9][0-9]*", number):
        raise InvalidPicture("Invalid picture address.")
    with _locks[int(hold, 16) % len(_locks)]:
        saved = holds.pictures(hold)
        if len(number) > len(str(saved["count"])) or (index := int(number)) > saved["count"]:
            raise InvalidPicture("The picture does not belong to this send.")
        result = saved["results"].get(number)
        if result is None:
            result = _store(saved, index, name, media_type, data, too_large)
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
