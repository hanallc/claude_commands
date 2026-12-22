"""Keep a message when the signed action no longer fits the item."""

from __future__ import annotations

import hashlib
import html
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file
from scripts.lib.user_zone import user_zone
from scripts.production import list_destination, list_records, staff, the_list
from scripts.review_links import review_actions, review_link

FOLDER = ".review-link-unapplied"


class NoNote(Enum):
    ABSENT = "no unapplied action"


@dataclass(frozen=True)
class Note:
    keeper: staff.StaffId
    identity: str
    hold: str
    request: str
    action: str
    time: str
    reason: str
    changed: str
    words: str
    producer: staff.StaffId
    ask: str
    row: str

    def reply(self) -> dict[str, object]:
        return {"state": "saved", "kept": True, "applied": False, "action": self.action,
                "reason": self.reason, "words_saved": bool(self.words.strip()), "answer": "",
                "delivery_pending": False, "detail_unavailable": True}

    def feedback(self) -> list_records.PageFeedback:
        message = f"nate pressed {self.action} on {self.identity}. The action was not applied."
        if self.words:
            message += "\n" + self.words
        return list_records.PageFeedback(self.request, message, action="not-applied",
                                         form_words=self.words, recipient=self.producer)


def _path(root: Path, keeper: str, identity: str) -> Path:
    key = hashlib.sha256(f"{keeper}/{identity}".encode()).hexdigest()
    return root / FOLDER / f"{key}.json"


def _read(path: Path) -> Note | NoNote:
    try:
        fields = cast(dict[str, str], json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return NoNote.ABSENT
    return Note(staff.StaffId(fields["keeper"]), fields["identity"], fields["hold"], fields["request"], fields["action"],
                fields["time"], fields["reason"], fields["changed"], fields["words"],
                staff.StaffId(fields["producer"]), fields["ask"], fields["row"])


def find(root: Path, request: str) -> Note | NoNote:
    """Look for an interrupted write only during recovery."""
    for path in (root / FOLDER).glob("*.json"):
        note = _read(path)
        if isinstance(note, Note) and note.hold == request:
            return note
    return NoNote.ABSENT


def note_html(keeper: str, identity: str) -> str:
    note = _read(_path(review_link.review_root(), keeper, identity))
    if not isinstance(note, Note):
        return ""
    zone = user_zone()
    time = datetime.fromisoformat(note.time).astimezone(zone).strftime("%H:%M %Z")
    changed = datetime.fromisoformat(note.changed).astimezone(zone).strftime("%H:%M %Z")
    reason = html.escape(note.reason)
    if note.ask:
        reason = f"The request changed at {changed}" + (f": {reason}" if reason else ".")
    words = f'\nYou wrote: “{html.escape(note.words)}”' if note.words else ""
    return ('<div class="unapplied-save" style="border-left:3px solid var(--warning);padding:4px 10px;'
            'margin:8px 0;white-space:pre-wrap;overflow-wrap:anywhere">'
            f'<strong style="color:var(--warning)">Your {html.escape(note.action)} at {time} was not applied.</strong> {reason}{words}</div>')


def clear(root: Path, keeper: staff.StaffId, identity: str) -> None:
    path = _path(root, keeper, identity)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    atomic_file.sync_folder(path.parent)


def clear_review(root: Path, row: str) -> None:
    """Remove only the note for the question that nate answered."""
    for path in (root / FOLDER).glob("*.json"):
        note = _read(path)
        if isinstance(note, Note) and note.row == row:
            clear(root, note.keeper, note.identity)


def keep(root: Path, fields: Mapping[str, list[str]], request: str, action: str, reason: str,
         time: datetime) -> Note:
    if "row" in fields:
        from scripts.review_links import answer_sources, review_items

        key = fields["row"][0]
        destination = the_list.review_fallback_destination(key)
        if not isinstance(destination, list_destination.ListDestination):
            members = staff.snapshot()
            row = review_items.read_reply_target(root, key, members)
            destination = review_actions.review_destination(row)
            if isinstance(row.source, review_items.QuestionSource) and not isinstance(destination, list_destination.ListDestination):
                source = answer_sources.conversation_source(row.source.record, members, create=True)
                if source is not None:
                    destination = source.destination
        if not isinstance(destination, list_destination.ListDestination):
            raise OSError("The Review item has no List destination.")
        keeper, identity = destination.keeper, f"L{destination.number}"
    else:
        keeper, identity = staff.StaffId(fields["keeper"][0]), fields["id"][0]
    path = _path(root, keeper, identity)
    hold = request
    request = fields.get("request", [hold])[0]
    previous = _read(path)
    if isinstance(previous, Note) and previous.request == request:
        return previous
    item = list_records.load(keeper, identity)
    words = fields.get("feedback", fields.get("words", [""]))[0]
    if fields.get("action", [""])[0] in ("edit-title", "edit-description"):
        words = cast(list[str], json.loads(words))[1]
    ask = fields.get("ask", [""])[0]
    changed = item.updated if isinstance(item.updated, datetime) else time
    if ask:
        reason = ""
        old = next((row for row in item.asks if row.ask_id == ask), None)
        if old and old.kind is list_records.AskKind.APPROVAL and action == "Go":
            action = "Approved"
        if old and isinstance(old.closed, datetime):
            changed = old.closed
        for entry in reversed(item.log):
            if isinstance(entry.what, list_records.AskWithdrawn) and entry.what.ask.ask_id == ask:
                reason = entry.what.reason
                break
        if old:
            replacement = next((row for row in item.asks if row.is_open and row.kind == old.kind
                                and row.opened >= changed and row.ask_id != ask), None)
            if replacement:
                changed = replacement.opened
    note = Note(keeper, identity, hold, request, action, time.isoformat(), reason, changed.isoformat(),
                words, item.producer, ask, fields.get("row", [""])[0])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.sync_folder(root)
    atomic_file.write_text_atomic(path, json.dumps(asdict(note)), new_file_mode=0o600)
    return note


def finish(note: Note, deliver: Callable[[review_actions.ListFeedbackDelivery], None]) -> dict[str, object]:
    """Reuse the saved feedback key if a stop interrupted delivery."""
    feedback = the_list.save_feedback(note.keeper, note.identity, note.feedback())
    if feedback.state != "sent":
        deliver(review_actions.ListFeedbackDelivery(note.keeper, note.identity, note.request))
        item = list_records.load(note.keeper, note.identity)
        if the_list.feedback_requests(item)[note.request].state != "sent":
            raise OSError("The producer message is pending.")
    return note.reply()
