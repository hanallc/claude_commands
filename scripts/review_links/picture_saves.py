"""Store pictures after the words.

Send X-Save-Pictures with the words. Use encodeURIComponent(JSON.stringify(rows)).
Each row has id (24 lowercase hex digits), name, number (from 1) and count.
Keep images empty on a new filing. Keep the IDs and numbers across retries.
After success, POST raw bytes to /console/save-picture?hold=...&id=...&name=...
Use URLSearchParams and the file Content-Type. Send zero bytes for a read failure.
For a file above the byte limit, send zero bytes with X-Picture-Too-Large: 1.
HTTP 200 ends retries. The result field is stored or unreadable (with name and reason).
Retry a lost response or HTTP 503 (result retry) with the same IDs.
The browser can confirm the words before it sends any pictures.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from urllib.parse import parse_qsl, unquote, urlsplit

from scripts.production import list_destination, list_records, staff, the_list
from scripts.review_links import (
    change_page, images, list_page, new_item_dialog, review_actions, review_items, review_submissions, send_hold,
)

# Serialize uploads for one hold without blocking word saves during image validation.
_locks = tuple(threading.Lock() for _ in range(64))


@dataclass(frozen=True)
class Picture:
    name: str
    number: int


def declared(manifest: str, identity: str, name: str) -> Picture:
    rows = cast(list[dict[str, object]], json.loads(unquote(manifest)))
    for index, row in enumerate(rows, 1):
        if (row.get("id") == identity and row.get("name") == name and row.get("number") == index
                and row.get("count") == len(rows)):
            return Picture(" ".join(name.splitlines()) or f"Picture {index}", index)
    raise ValueError("The picture does not belong to this send.")


def batch(manifest: str, saved: send_hold.PendingFile, response: send_hold.HeldResponse) -> send_hold.PictureBatch:
    """Keep only the address of the saved words after confirmation."""
    target: dict[str, str] = {}
    try:
        body = base64.b64decode(saved["body"])
        if not body.lstrip().startswith(b"{"):
            fields = dict(parse_qsl(body.decode()))
            target = {key: fields[key] for key in ("keeper", "id", "row", "image") if key in fields}
        reply = cast(object, json.loads(response.body))
        if isinstance(reply, dict):
            for key in ("picture_submission", "picture_answer", "list_key"):
                value = cast(dict[str, object], reply).get(key)
                if isinstance(value, str):
                    target[key] = value
    except (ValueError, RecursionError):
        pass
    target["path"] = urlsplit(saved["path"]).path
    return send_hold.PictureBatch(manifest=manifest, target=target, results={})


def _notice(root: Path, target: dict[str, str], key: str, line: str) -> None:
    if "picture_submission" in target:
        scoped = new_item_dialog.read_submission_key(target["picture_submission"])
        with review_submissions.scoped_submission(scoped) as located:
            recipient = located.destination.owner
        label = scoped.item_id
    elif target["path"] == images.PAGE_PATH:
        label = target["image"]
        recipient = images.attach_answer_picture(root, label, target.get("picture_answer", ""), line)
    else:
        keeper, label = target.get("keeper", ""), target.get("id", "")
        if "list_key" in target:
            keeper, _, label = target["list_key"].partition("/")
        if row := target.get("row"):
            destination = the_list.review_fallback_destination(row)
            if not isinstance(destination, list_destination.ListDestination):
                item = review_items.read_reply_target(root, row, staff.snapshot())
                destination = review_actions.review_destination(item)
                if not isinstance(destination, list_destination.ListDestination):
                    _ = change_page.send_to_staff(item.owner, change_page.SENDER, f"{row}\n{line}", key=key)
                    return
            keeper, label = destination.keeper, f"L{destination.number}"
        owner = staff.StaffId(keeper)
        item_record = list_records.load(owner, label)
        feedback = list_records.PageFeedback(key, f"{label}\n{line}", action="action-words", recipient=item_record.producer)
        if the_list.save_feedback(owner, label, feedback).state != "sent":
            list_page.deliver(review_actions.ListFeedbackDelivery(owner, label, key))
        return
    _ = change_page.send_to_staff(recipient, change_page.SENDER, f"{label}\n{line}", key=key)


def receive(root: Path, holds: send_hold.Holds, hold: str, identity: str, name: str,
            media_type: str, data: bytes, *, too_large: bool = False) -> dict[str, str]:
    if not send_hold.valid_hold_id(hold) or not send_hold.valid_hold_id(identity):
        raise ValueError("Invalid picture address.")
    with _locks[int(hold, 16) % len(_locks)]:
        saved = holds.pictures(hold)
        picture = declared(saved["manifest"], identity, name)
        if previous := saved["results"].get(identity):
            return previous
        limits = new_item_dialog.read_new_item_limits()
        target = saved["target"]
        try:
            if not data and not too_large:
                raise review_submissions.SubmissionError("The browser could not read the picture.")
            if too_large:
                raise review_submissions.SubmissionError(f"The picture exceeds {limits.image_bytes} bytes.")
            used = sum(int(row.get("bytes", "0")) for row in saved["results"].values())
            if picture.number > limits.images or used + len(data) > limits.total_image_bytes:
                raise review_submissions.SubmissionError("The pictures exceed the attachment limits.")
            path = review_submissions.save_picture_bytes(media_type, data)
            if "picture_submission" in target:
                scoped = new_item_dialog.read_submission_key(target["picture_submission"])
                review_submissions.attach_picture(scoped, picture.number, path)
            result = {"result": "stored", "name": picture.name, "path": str(path), "bytes": str(len(data))}
            line = f"Picture {picture.number} ({picture.name}) {path}"
        except review_submissions.SubmissionError as error:
            reason = " ".join(str(error).splitlines())
            result = {"result": "unreadable", "name": picture.name, "reason": reason}
            line = f"Picture {picture.number} ({picture.name}) {reason}"
        key = hashlib.sha256(f"{hold}/{identity}".encode()).hexdigest()[:32]
        _notice(root, target, key, line)
        holds.record_picture(hold, identity, result)
        return result
