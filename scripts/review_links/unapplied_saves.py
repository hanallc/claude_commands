"""Keep a message when the signed action no longer fits the item."""

from __future__ import annotations

import hashlib
import html
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from enum import Enum
from glob import escape
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, conf
from scripts.lib.user_zone import user_zone
from scripts.production import list_destination, list_records, record_store, staff, the_list
from scripts.review_links import change_page, go_ledger, pasted_image, review_actions, review_items, review_link

FOLDER = ".review-link-unapplied"
LOST_GO_REASON = "The server lost its record."
LOST_WORDS_REASON = "The team has the Go. The server lost these words."
# The item holds each of these answers, so only the words are lost.
LOST_ANSWER_REASONS = {
    list_records.AskKind.CHOICE: "The item has this answer. The server lost its record. Check that the team has the answer and these words.",
    list_records.AskKind.APPROVAL: "The item has this approval. The server lost its record. Check that the team has the approval and these words.",
}
LOST_WORDS_REASONS = (LOST_WORDS_REASON, *LOST_ANSWER_REASONS.values())
LOST_GO_MESSAGE = ("The action was not applied. The server lost the record of this Go. The ask stays closed. "
                   "Open a new ask if the work still needs a Go.")


UNSAVED_REASON = "The server did not save it."
# The words of the browser for a Go that the server saved without them.
OTHER_WORDS_REASONS = {kind: f"Your words are not in the saved {kind}." for kind in ("Go", "answer", "approval")}
OTHER_WORDS_MESSAGES = {reason: f"The saved {kind} does not have these words. The words do not change it."
                        for kind, reason in OTHER_WORDS_REASONS.items()}
UNSENT_REASONS = (UNSAVED_REASON, *OTHER_WORDS_REASONS.values())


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
    replacement: str

    @property
    def shown(self) -> bool:
        """Show no note when only the words are lost, or after a later answer took the place of a lost Go."""
        return self.reason not in LOST_WORDS_REASONS and not (self.reason == LOST_GO_REASON and self.replacement)

    def reply(self) -> dict[str, object]:
        reply: dict[str, object] = {"state": "saved", "kept": True, "applied": False, "action": self.action,
                "reason": self.reason, "words_saved": bool(self.words.strip()), "answer": "",
                "delivery_pending": False, "detail_unavailable": True}

        if self.action == "Not fixed":
            reply["not_fixed_receipt"] = {"request": self.request, "state": "delivered"}
        return reply

    def message(self, reason: str = "") -> str:
        result = "The action was not applied."
        if self.reason in LOST_WORDS_REASONS:
            result = self.reason
        elif self.reason == LOST_GO_REASON:
            result = LOST_GO_MESSAGE
        elif self.reason == UNSAVED_REASON:
            result = f"The action was not applied. {self.reason} These words do not count as a Go or an answer."
        elif self.reason in OTHER_WORDS_MESSAGES:
            result = OTHER_WORDS_MESSAGES[self.reason]
        lines = (f"{_pressed(self.action, self.identity)} {result}",
                 f"Reason: {reason}" if reason else "", self.words)
        return "\n".join(line for line in lines if line)

    def feedback(self) -> list_records.PageFeedback:
        return list_records.PageFeedback(self.request, self.message(), action="not-applied",
                                         form_words=self.words, recipient=self.producer)


def _pressed(action: str, identity: str) -> str:
    return f"nate pressed {action} on {identity}."


def button_name(path: str, fields: Mapping[str, list[str]]) -> str:
    if path == go_ledger.GO_NO_PATH:
        return "No"
    if path == go_ledger.GO_PATH:
        if "answer" in fields:
            return fields["answer"][0]
        item = list_records.load(staff.StaffId(fields["keeper"][0]), fields["id"][0])
        if any(ask.ask_id == fields["ask"][0] and ask.kind is list_records.AskKind.APPROVAL for ask in item.asks):
            return "Approved"
        return "Go"
    action = fields.get("action", fields.get("outcome", [""]))[0]
    if action == "answer-question":
        answer = fields["answer"][0]
        return "Answer" if answer == "words" else list_records.FoundWorkAnswer(answer).label
    if action == "choose-mockup":
        return "Mockup first" if fields["words"][0] == "first" else "No mockup"
    if action == "question" and "question_id" in fields:
        return "Ask question back"
    labels = {"remove": "Close item", "not works": "Not fixed" if "action" in fields else "Does not work",
              "top": "Make top priority", "clear-top": "Clear top priority", "read": "Mark read",
              "question": "Ask question", "feedback": "Send feedback"}
    return labels.get(action, action.replace("-", " ").capitalize())


def _key(keeper: str, identity: str) -> str:
    return hashlib.sha256(f"{keeper}/{identity}".encode()).hexdigest()


def _read(path: Path) -> Note | NoNote:
    try:
        raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
        if not isinstance(raw, dict) or not all(isinstance(value, str) for value in cast(dict[str, object], raw).values()):
            return NoNote.ABSENT
        fields = cast(dict[str, str], raw)
        note = Note(staff.StaffId(fields["keeper"]), fields["identity"], fields["hold"], fields["request"],
                    fields["action"], fields["time"], fields["reason"], fields["changed"], fields["words"],
                    staff.StaffId(fields["producer"]), fields["ask"], fields["row"], fields["replacement"])
        for stamp in (note.time, note.changed):
            if datetime.fromisoformat(stamp).tzinfo is None:
                return NoNote.ABSENT
        return note
    except (FileNotFoundError, ValueError, KeyError):
        return NoNote.ABSENT


def find(root: Path, hold: str) -> Note | NoNote:
    for path in (root / FOLDER).glob(f"*.{escape(hold)}.json"):
        note = _read(path)
        if isinstance(note, Note) and note.hold == hold:
            return note
    return NoNote.ABSENT


def _item_notes(keeper: str, identity: str) -> list[Note]:
    paths = (review_link.review_root() / FOLDER).glob(f"{_key(keeper, identity)}.*.json")
    return [note for path in paths if isinstance(note := _read(path), Note)]


def lost_goes(keeper: str, identity: str) -> set[str]:
    """Return each ask whose Go the server lost."""
    return {note.ask for note in _item_notes(keeper, identity) if note.reason == LOST_GO_REASON}


def has_words(root: Path, keeper: str, item: list_records.ListItem, ask: str, action: str, words: str) -> bool:
    """Tell if the producer gets these words of this answer. A later answer removes the note, but the message stays on the item.

    The message does not name its ask, so it never counts for an ask that is open.
    A text that a page could not send does not count while its ask waits, because nate can press again.
    """
    is_open = any(entry.ask_id == ask and entry.state is list_records.GoState.OPEN for entry in item.asks)
    waits = is_open and item.state is not list_records.ItemState.CLOSED
    paths = (root / FOLDER).glob(f"{_key(keeper, item.id)}.*.json")
    return (any(isinstance(note := _read(path), Note) and (note.ask, note.action, note.words.strip()) == (ask, action, words)
                and not (waits and note.reason in UNSENT_REASONS)
                for path in paths)
            or not is_open
            and any(notice.action == "not-applied" and notice.form_words.strip() == words
                    and notice.words.startswith(_pressed(action, item.id))
                    for notice in the_list.feedback_requests(item).values()))


def note_html(keeper: str, identity: str) -> str:
    """Show the newest note of an action, and each text that a page could not send."""
    notes = sorted((entry for entry in _item_notes(keeper, identity) if entry.shown),
                   key=lambda entry: datetime.fromisoformat(entry.time), reverse=True)
    newest = next((note for note in notes if note.reason not in UNSENT_REASONS), None)
    return "".join(_note_box(note) for note in notes if note is newest or note.reason in UNSENT_REASONS)


def _note_box(note: Note) -> str:
    if note.reason in UNSENT_REASONS:
        # The time of the press is unknown.
        title = f"Your {html.escape(note.action)} was not applied." if note.reason == UNSAVED_REASON else ""
        return _box(title or note.reason, note.reason if title else "", note.words)
    changed = datetime.fromisoformat(note.changed).astimezone(user_zone()).strftime("%H:%M %Z")
    reason = note.reason
    if note.replacement:
        reason = f"The request changed at {changed}" + (f": {reason}" if reason else ".")
    elif note.ask and note.reason != LOST_GO_REASON:
        # The time of a lost record is unknown.
        reason = f"{reason} ({changed})"
    return _box(_not_applied(note.action, datetime.fromisoformat(note.time)), reason, note.words)


def lost_go_html(time: datetime) -> str:
    """Show a lost Go that has no saved words."""
    return _box(_not_applied("Go", time), LOST_GO_REASON)


def _not_applied(action: str, time: datetime) -> str:
    return f'Your {html.escape(action)} at {time.astimezone(user_zone()).strftime("%H:%M %Z")} was not applied.'


def _box(title: str, reason: str, words: str = "") -> str:
    text = f'\nYou wrote: “{pasted_image.render_words(words, html.escape)}”' if words else ""
    reason = html.escape(reason)
    # Some notes show the reason as the title. The quoted words never identify the reason.
    return (f'<div class="unapplied-save" data-unapplied-reason="{reason or html.escape(title)}" '
            'style="border-left:3px solid var(--warning);padding:4px 10px;'
            'margin:8px 0;white-space:pre-wrap;overflow-wrap:anywhere">'
            f'<strong style="color:var(--warning)">{title}</strong> {reason}{text}</div>')


def _remove(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        return
    atomic_file.sync_folder(path.parent)


def clear(root: Path, keeper: staff.StaffId, identity: str, answer: str) -> None:
    asks = list_records.load(keeper, identity).asks
    answered = next((ask for ask in asks if ask.ask_id == answer), None)
    for path in (root / FOLDER).glob(f"{_key(keeper, identity)}.*.json"):
        note = _read(path)
        if not isinstance(note, Note) or not note.ask:
            continue
        old = next((ask for ask in asks if ask.ask_id == note.ask), None)
        later = (not note.replacement and old and answered and old.kind == answered.kind
                 and asks.index(answered) > asks.index(old) and answered.opened >= datetime.fromisoformat(note.time))
        if later and note.reason == LOST_GO_REASON:
            # The file stays: without it, the lost Go shows as sent again.
            atomic_file.write_text_atomic(path, json.dumps(asdict(replace(note, replacement=answer))), new_file_mode=0o600)
        elif later or answer == note.ask or answer == note.replacement and note.reason != LOST_GO_REASON:
            _remove(path)


def clear_review(root: Path, row: str) -> None:
    for path in (root / FOLDER).glob("*.json"):
        note = _read(path)
        if isinstance(note, Note) and note.row == row:
            _remove(path)


def _destination(root: Path, fields: Mapping[str, list[str]]) -> tuple[staff.StaffId, str] | review_items.ReviewItem:
    if "studio_item" in fields:
        keeper, identity = fields["studio_item"][0].split("/")
        return staff.StaffId(keeper), identity
    if "row" not in fields:
        return staff.StaffId(fields["keeper"][0]), fields["id"][0]
    key = fields["row"][0]
    try:
        destination = the_list.review_fallback_destination(key)
    except list_records.ListError:
        # Two items link this record. The words go to the item where nate pressed.
        if "list_item" in fields:
            keeper, identity = fields["list_item"][0].split("/")
            return staff.StaffId(keeper), identity
        return review_items.read_reply_target(root, key, staff.snapshot())
    if not isinstance(destination, list_destination.ListDestination):
        members = staff.snapshot()
        row = review_items.read_reply_target(root, key, members)
        destination = review_actions.review_destination(row)
        if not isinstance(destination, list_destination.ListDestination):
            if not isinstance(row.source, review_items.QuestionSource):
                return row
            from scripts.review_links import answer_sources
            source = answer_sources.conversation_source(row.source.record, members, create=True)
            if source is None:
                return row
            destination = source.destination
    return destination.keeper, f"L{destination.number}"


def _change(item: list_records.ListItem, ask: str, reason: str, time: datetime) -> tuple[str, datetime, str]:
    if isinstance(item.closed, datetime):
        return reason, item.closed, ""
    changed = item.updated if isinstance(item.updated, datetime) else time
    if not ask:
        return reason, changed, ""
    for index, entry in enumerate(item.log):
        if not isinstance(entry.what, list_records.AskWithdrawn) or entry.what.ask.ask_id != ask:
            continue
        old = entry.what.ask
        for event in item.log[index + 1:]:
            if isinstance(event.what, list_records.AskOpened):
                new = event.what.ask
                if (new.kind, new.target, new.team) == (old.kind, old.target, old.team):
                    return entry.what.reason, new.opened, new.ask_id
        return reason, entry.time, ""
    return reason, changed, ""


def keep(root: Path, fields: Mapping[str, list[str]], request: str, action: str, reason: str,
         time: datetime) -> Note:
    hold = request
    previous = find(root, hold)
    if isinstance(previous, Note):
        return previous
    request = fields.get("request", [hold])[0]
    row = fields.get("row", [""])[0]
    words = fields.get("feedback", [""])[0] or fields.get("schedule_words", [""])[0] or fields.get("words", [""])[0]
    match fields.get("action", [""])[0]:
        case "edit-title" | "edit-description":
            words = cast(list[str], json.loads(words))[1]
        case "delete-picture" | "choose-mockup":
            words = ""  # The form sends the picture ID or the choice here. nate wrote no words.
        case _:
            pass
    ask = fields.get("ask", fields.get("question_id", [""]))[0]
    try:
        target = _destination(root, fields)
    except review_items.ReviewRecordMissing:
        # The record names no owner after its removal. The List producer gets the words.
        target = record_store.list_keeper_row(conf.read("console"), staff.snapshot())
    if isinstance(target, staff.StaffRow):
        keeper, identity = staff.StaffId(""), row
        producer, changed, replacement = target.id, time, ""
    elif isinstance(target, review_items.ReviewItem):
        keeper, identity = staff.StaffId(""), row
        # A change with no date gives no time of its last update.
        updated = target.times.updated
        producer, changed, replacement = target.owner, updated if isinstance(updated, datetime) else time, ""
    else:
        keeper, identity = target
        item = list_records.load(keeper, identity)
        producer = item.producer
        reason, changed, replacement = (reason, time, "") if reason in UNSENT_REASONS else _change(item, ask, reason, time)
    note = Note(keeper, identity, hold, request, action, time.isoformat(), reason, changed.isoformat(),
                words, producer, ask, row, replacement)
    path = root / FOLDER / f"{_key(keeper, identity)}.{hold}.json"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_file.sync_folder(root)
    atomic_file.write_text_atomic(path, json.dumps(asdict(note)), new_file_mode=0o600)
    return note


def _review_comment(note: Note) -> bool:
    """Save the message of a Review row. A missing record keeps the delivery identity of its first send."""
    root = review_link.review_root()
    status = change_page.DeliveryStatus(root)
    words = note.feedback().words
    try:
        item = review_items.read_reply_target(root, note.row, staff.snapshot())
        title = item.title
    except review_items.ReviewRecordMissing:
        item, title = None, note.row
    if note.reason:
        title += f"\nReason: {note.reason}"

    def comment(delivery: review_actions.ReviewActionWordsDelivery | review_actions.NoReviewActionWordsDelivery) -> str:
        del delivery
        if item is not None:
            review_actions.record_action(item, note.message(note.reason), root=root)
        return ""

    delivery, _ = review_actions.save_unapplied_words(note.row, note.producer, title, note.action, words,
                                                       comment, status, revision=note.hold)
    if not isinstance(delivery, change_page.MessageDelivery):
        return True
    outcome = change_page.deliver_with_outcome(delivery, status)
    # A sender that holds an unknown result does not complete the message. Only a durable copy does.
    return (isinstance(outcome, change_page.DeliveryConfirmed)
            or (isinstance(outcome, change_page.DeliveryUnconfirmed) and outcome.kept))


def finish(note: Note, deliver: Callable[[review_actions.ListFeedbackDelivery], None]) -> bool:
    """Return False only when the caller must send again. The List timer repeats each message saved on an item."""
    if not note.keeper:
        return _review_comment(note)
    feedback = the_list.save_feedback(note.keeper, note.identity, note.feedback())
    if feedback.state != "sent":
        try:
            deliver(review_actions.ListFeedbackDelivery(note.keeper, note.identity, note.request))
        except (OSError, ValueError, RuntimeError) as error:
            print(f"review-links producer message {note.request}: {error}", file=sys.stderr)
    return True
