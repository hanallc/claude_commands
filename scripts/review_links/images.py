"""Store console images and temporary change images in separate folders."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import secrets
import shutil
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from importlib import import_module
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast, override
from urllib.parse import parse_qs

from scripts.console_text import check as console_text
from scripts.notify.review import CaptionLayout

from scripts.lib import atomic_file, conf, file_lock, machines
from scripts.lib.user_zone import shown_time
from scripts.message import review_hold
from scripts.production.delivery_state import QuestionSendState
from scripts.production import new_item_answer, record_store, staff, the_list
from scripts.review_links import pasted_image, staff_names
from scripts.review_links import question_record
from scripts.review_links import change_browser, change_page, console, image_store, page_frame, page_question, page_version
from scripts.review_links import review_link, send_hold

PAGE_NAME = "images.html"
PAGE_PATH = f"/{change_page.CONSOLE_FOLDER}/{PAGE_NAME}"
LOCK = image_store.LOCK
SENDER = Path(__file__).stem
# Each answer button and the first line of the message that it sends to the owner.
# Feedback always means the image is not approved.
ANSWERS = {"approved": image_store.APPROVED_ANSWER, "feedback": "your image is not approved. The feedback follows."}
# A page loaded before the answer buttons existed can still post delete.
ACTIONS = frozenset(("delete", "question", "retry", *ANSWERS))
ANSWER_PREFIX = image_store.ANSWER_PREFIX
NEW_PICTURE_REQUEST = "Show the user a new picture unless the feedback asks you to skip it."


NO_OPEN_QUESTIONS: Mapping[str, QuestionSendState] = MappingProxyType({})


@dataclass(frozen=True)
class ImageReview:
    record: image_store.ImageRecord
    open_questions: Mapping[str, QuestionSendState] = NO_OPEN_QUESTIONS

    def visible(self) -> bool:
        if self.open_questions:
            return any(not delivery.waits for delivery in self.open_questions.values())
        return "feedback_at" not in self.record


class AnswerNotSent(Exception):
    """The server could not save or send the answer."""


@dataclass(frozen=True)
class ImageAnswerSent:
    """The answer reached each recipient or a pause hold."""


class ImageRecipientReading(Enum):
    CURRENT = "resolve the recipients for an older form"


@dataclass(frozen=True)
class _AnswerDraft:
    action: str
    words: str
    round_id: str | None

    def key(self, folder: Path, registered_at: str) -> str:
        parts = [registered_at, self.action, self.words]
        if self.round_id is not None:
            parts.append(self.round_id)
        return change_page.review_delivery_key(folder / image_store.RECORD, folder.name, json.dumps(parts))


def images_root(root: Path) -> Path:
    return root / image_store.IMAGES_FOLDER


def page_url() -> str:
    """Return the fixed Mockups page path; the console's browser token signs its deletes."""
    _ = change_page.console_folder(review_link.review_root().resolve())
    return PAGE_PATH


def image_path(record: image_store.ImageRecord, file: str = "") -> str:
    return f"/{image_store.IMAGES_FOLDER}/{record['id']}/{file or record['file']}"


def shown_files(record: image_store.ImageRecord) -> tuple[tuple[str, str], ...]:
    """Return each image's label and file: a pair shows Before, then After; a sequence shows each name in order.

    One image has no label.
    """
    if "sequence" in record:
        return tuple((step["name"], step["file"]) for step in record["sequence"])
    if "before" in record:
        return ("Before", record["before"]), ("After", record["file"])
    return ("", record["file"]),


def records(root: Path, *, unavailable: set[str] | None = None) -> list[image_store.ImageRecord]:
    """Read every registered image, oldest first; an unreadable record prints one line and stays out."""
    folder = images_root(root)
    found: list[image_store.ImageRecord] = []
    try:
        entries = sorted(folder.iterdir())
    except FileNotFoundError:
        return found
    except OSError:
        if unavailable is None:
            raise
        unavailable.add('image records')
        return found
    for entry in entries:
        try:
            if image_store.IDENTITY.fullmatch(entry.name) and not entry.is_symlink() and entry.is_dir():
                found.append(image_store.read_record(entry))
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            print(f"review-links images: {error}", file=sys.stderr)
            if unavailable is not None:
                unavailable.add(f'image {entry.name}')
    # A new image goes to the end, so the cards above it keep their places.
    return sorted(found, key=lambda record: record["registered_at"])


def question_delivery(status: change_page.DeliveryStatus, saved: change_page.SavedQuestionDelivery
                      ) -> QuestionSendState:
    """Read the delivery state while the caller holds the delivery lock."""
    delivery = change_page.question_delivery_view(status, saved)
    if delivery.state in (QuestionSendState.READY, QuestionSendState.PREPARED) and status.startup_recovery_pending.is_set():
        return QuestionSendState.SENDING
    return delivery.state


def image_review(status: change_page.DeliveryStatus, record: image_store.ImageRecord) -> ImageReview:
    open_questions = [question_record.read(saved) for saved in record.get('questions', []) if saved['answer'] is None]
    if not open_questions:
        return ImageReview(record)
    target = change_page.image_question_target(images_root(status.root) / record['id'] / image_store.RECORD, record)
    with status.locked():
        return ImageReview(record, {
            question.question_id: question_delivery(status, target.saved(question))
            for question in open_questions
        })


def waiting_images(request: console.NewsRequest, *, status: change_page.DeliveryStatus | None = None) -> frozenset[str]:
    """Name the images that wait for the user, for the console's new mark."""
    if status is None:
        status = change_page.DeliveryStatus(request.root)
    waiting: set[str] = set()
    for record in records(request.root):
        if image_review(status, record).visible():
            answers = [saved['question_id'] for saved in record.get('questions', []) if saved['answer'] is not None]
            waiting.add(record['id'] + (':'+answers[-1] if answers else ''))
    return frozenset(waiting)


def register(image: Path, title: str, owner: staff.StaffId, subject: str,
             *, look_for: tuple[str, ...] = (), before: Path | None = None,
             list_item: str | None = None, two_halves: bool = False,
             sequence: tuple[tuple[Path, str], ...] = ()) -> image_store.ImageRecord:
    """Register one image, a before and after pair, or a named sequence for its staff owner.

    A sequence names every image in order, and image is its first image.
    """
    title = title.strip()
    if title.splitlines() != [title]:
        raise ValueError("The image title must be one nonempty line.")
    limit = conf.read("review_links").whole("max_chars.image_title")
    if len(title) > limit:
        raise ValueError(f"--title has {len(title)} characters. The limit is {limit}. Put the details in --look-for lines.")
    lines = tuple(line.strip() for line in look_for)
    if any(line.splitlines() != [line] for line in lines):
        raise ValueError("Each --look-for value must be one nonempty line.")
    if staff.snapshot().by_id(owner) is None:
        raise ValueError(f"no staff record for owner {owner}")
    if two_halves and (before is not None or sequence):
        raise ValueError("Use two halves with a single image.")
    names = tuple(name.strip() for _, name in sequence)
    if sequence and (len(sequence) < 2 or before is not None):
        raise ValueError("Give two or more images for a sequence, and no before image.")
    if any(name.splitlines() != [name] for name in names):
        raise ValueError("Each --name value must be one nonempty line.")
    if any(len(name) > limit for name in names):
        raise ValueError(f"Each --name has at most {limit} characters.")
    layout: CaptionLayout = "single picture"
    if before is not None:
        layout = "before and after pair"
    elif two_halves:
        layout = "picture with two halves"
    elif sequence:
        layout = "sequence of images"
    caption = "\n".join((title, *(f"Look for: {line}" for line in lines)))
    console_text.require(caption, "image caption", caption_layout=layout)
    console_text.require(names, "list field")
    with record_store.list_destination_lock() if list_item is not None else nullcontext():
        keeper = the_list.image_list_keeper(list_item) if list_item is not None else None
        return image_store.register_file(image, images_root(review_link.review_root().resolve()),
                                         title, str(owner), subject, look_for=lines, before=before,
                                         list_item=list_item, list_keeper=keeper, sequence=sequence)


def delete(root: Path, identity: str) -> None:
    if not image_store.IDENTITY.fullmatch(identity):
        raise ValueError(f"{identity}: not an image id")
    directory = images_root(root)
    if not directory.is_dir():
        raise ValueError(f"no image {identity}")
    folder = directory / identity
    with file_lock.exclusive(directory / LOCK):
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"no image {identity}")
        record = image_store.read_record(folder)
        _remove(directory, _image_answers(directory, record))


def replace_older_copies(root: Path, record: image_store.ImageRecord) -> tuple[str, ...]:
    """Remove the owner's older copies of this picture that still wait for a first answer or question.

    A copy matches on owner, List item and title. The user then sees one card for the picture.
    """
    directory = images_root(root)
    replaced: list[str] = []
    if not directory.is_dir():
        return ()
    with file_lock.exclusive(directory / LOCK):
        for older in records(root):
            if (older["id"] == record["id"] or older["owner"] != record["owner"]
                    or older.get("list_item") != record.get("list_item") or older["title"] != record["title"]
                    or "feedback_at" in older or older.get("questions")):
                continue
            saved = _image_answers(directory, older)
            if saved["attempts"]:
                continue
            saved["replaced_by"] = record["id"]
            _remove(directory, saved)
            replaced.append(older["id"])
    return tuple(replaced)


def _remove(directory: Path, saved: image_store.ImageAnswers) -> None:
    """Keep the answers file, then remove the picture folder. The caller holds the lock."""
    if "list_item" in saved and "list_keeper" not in saved:
        saved["list_keeper"] = the_list.image_list_keeper(saved["list_item"])
    image_store.write_answers(directory, saved)
    shutil.rmtree(directory / saved["id"])


def console_token(root: Path) -> str:
    return change_browser.browser_manifest(change_page.console_folder(root))[0]


def request_token(token: str, identity: str) -> str:
    return hmac.new(token.encode(), ("image:" + identity).encode(), hashlib.sha256).hexdigest()


def owner_names(record: staff.StaffSnapshot, identity: str) -> tuple[str, str]:
    """Return the card's owner text, name and kind, and the group panel's owner text, the name alone."""
    member = record.by_id(staff.StaffId(identity))
    if member is None:
        unknown = f"Unknown session: {identity}"
        return unknown, unknown
    return f"{member.name} ({member.kind})", member.name


def zoom_link(record: image_store.ImageRecord, label: str, file: str, attributes: str = "") -> str:
    """Link one image to the shared zoom; the zoom badge shows its label."""
    path = html.escape(image_path(record, file), quote=True)
    alt, *_ = record["title"].splitlines() or [""]
    zoom_label = f' data-image-zoom-label="{html.escape(label, quote=True)}"' if label else ''
    return (f'<a data-image-zoom{zoom_label}{attributes} href="{path}" target="_blank" rel="noopener"><img src="{path}" '
            + f'alt="{html.escape(f"{label}: {alt}" if label else alt, quote=True)}" loading="lazy"></a>')


def picture(record: image_store.ImageRecord, label: str, file: str) -> str:
    """Link one image to the shared zoom; show its pair label above it and in the zoom."""
    linked = zoom_link(record, label, file)
    return f'<figure><figcaption>{html.escape(label)}</figcaption>{linked}</figure>' if label else linked


def sequence_pictures(record: image_store.ImageRecord, steps: list[image_store.SequenceImage]) -> str:
    """Show one image of a sequence with its place and name, the move buttons, and a strip of small pictures.

    Every image is in one zoom group, so the zoom moves through the whole sequence too.
    """
    count, identity = len(steps), record["id"]
    places = tuple(f"{index} of {count}: {step['name']}" for index, step in enumerate(steps, 1))
    large = "".join(zoom_link(record, place, step["file"],
                              f' data-sequence-image="{index}" data-sequence-label="{html.escape(step["name"], quote=True)}"'
                              + (" hidden" if index else ""))
                    for index, (place, step) in enumerate(zip(places, steps, strict=True)))
    thumbs = "".join(
        f'<li><button type="button" id="sequence-{identity}-{index}" data-sequence-show="{index}" '
        + f'aria-label="Show image {html.escape(place, quote=True)}" aria-current="{str(index == 0).lower()}">'
        + f'<img src="{html.escape(image_path(record, step["file"]), quote=True)}" alt="" loading="lazy"></button></li>'
        for index, (place, step) in enumerate(zip(places, steps, strict=True)))
    moves = tuple(f'<button type="button" id="sequence-{identity}-{name}" data-sequence-move="{step}" '
                  + f'aria-label="Show the {name} image" aria-keyshortcuts="{key}"{" disabled" if step < 0 else ""}>'
                  + f'{arrow}</button>'
                  for step, name, key, arrow in ((-1, "previous", "ArrowLeft", "‹"), (1, "next", "ArrowRight", "›")))
    return (f'<div class="image-sequence" id="sequence-{identity}" data-image-sequence tabindex="0" role="group" '
            + f'aria-label="{count} images; the left and right arrow keys move between them">'
            + f'<div class="sequence-bar">{moves[0]}<span class="sequence-place" aria-live="polite">'
            + f'<b data-sequence-index>1</b> of {count}</span>{moves[1]}'
            + f'<span class="sequence-name" data-sequence-name>{html.escape(steps[0]["name"])}</span>'
            + '<span class="sequence-hint" aria-hidden="true"><kbd data-sequence-key="-1">←</kbd> '
            + '<kbd data-sequence-key="1">→</kbd> to move</span></div>'
            + f'<div data-image-zoom-group>{large}</div><ol class="sequence-strip">{thumbs}</ol></div>')


def question_html(question: question_record.Question, open_questions: Mapping[str, QuestionSendState]) -> str:
    answer = question.answer
    if answer is not None:
        return page_question.answered_question_html(question, answer)
    failed = open_questions.get(question.question_id) is QuestionSendState.FAILED
    return page_question.open_question_html(question, failed=failed)


def _answer_form(identity: str, token: str, round_id: str, feedback_rows: int, *,
                 receiver: page_frame.SendReceiver = page_frame.SendWithoutName.UNAVAILABLE,
                 question_receiver: page_frame.SendReceiver = page_frame.SendWithoutName.UNAVAILABLE,
                 routes: str = "") -> str:
    closing_buttons = ''.join(
        page_frame.send_button(label, receiver, f'type="submit" name="action" value="{action}"')
        for action, label in (("approved", "Approved"), ("feedback", "Send Feedback")))
    returning_buttons = page_frame.send_button("Ask question", question_receiver,
                                              'type="submit" name="action" value="question"')
    return ('<form method="post" data-image-form>'
            + f'<input type="hidden" name="image" value="{identity}">'
            + f'<input type="hidden" name="token" value="{token}">'
            + f'<input type="hidden" name="feedback_round" value="{round_id}">'
            + f'<label for="feedback-{identity}">Feedback</label>'
            + f'<textarea id="feedback-{identity}" name="feedback" rows="{feedback_rows}" autocomplete="off" '
            + f'{pasted_image.ATTRIBUTE}></textarea>'
            + page_frame.review_action_groups(closing_buttons, returning_buttons)
            + routes + '<span role="status" data-image-status hidden></span></form>')


def _card_heading(record: image_store.ImageHeading) -> str:
    title = html.escape(record["title"])
    lines = "".join(f"<li>{html.escape(line)}</li>" for line in record["look_for"])
    look_for = f'<ul class="image-look-for">{lines}</ul>' if lines else ""
    return f'<h2 class="image-title">{title}</h2>{look_for}'


def card(record: image_store.ImageRecord, token: str, members: staff.StaffSnapshot, feedback_rows: int,
         names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT, *,
         open_questions: Mapping[str, QuestionSendState] = NO_OPEN_QUESTIONS, answers: ImageAnswerSnapshot | None = None,
         list_records: ImageListRecords | None = None, confirmed: ConfirmedDrafts | None = None) -> str:
    """Render an image card with its title, details, and actions."""
    pair = "before" in record
    if "sequence" in record:
        pictures = sequence_pictures(record, record["sequence"])
    else:
        pictures = "".join(picture(record, label, file) for label, file in shown_files(record))
    added = datetime.fromisoformat(record["registered_at"])
    owner, name = owner_names(members, record["owner"])
    names = staff_names.for_page(names, members)
    member = members.by_id(staff.StaffId(record["owner"]))
    shown_owner = (names.html(record["owner"], name) + f" ({names.role_label(member.kind, member.kind)})"
                   if member is not None else html.escape(owner))
    receiver = change_browser.receiver_names(members, (staff.StaffId(record["owner"]),))
    image_token = request_token(token, record["id"])
    answer_receiver, routes = image_answer_controls(record, members, answers, list_records,
                                                   image_token, confirmed)
    questions = sorted((question_record.read(saved) for saved in record.get('questions', [])),
                       key=lambda question: (question.answer is not None, int(question.question_id[1:])))
    round_id = feedback_round(answered_question_ids(record))
    return (f'<article id="image-{record["id"]}"{' class="pair"' if pair else ''} data-image="{record["id"]}" '
            + f'data-owner="{html.escape(record["owner"], quote=True)}" data-owner-name="{html.escape(name, quote=True)}">'
            + _card_heading(record) + '<dl class="image-details">'
            + f'<dt>Owner:</dt><dd>{shown_owner}</dd>'
            + f'<dt>For  :</dt><dd>{html.escape(record["subject"])}</dd>'
            + f'<dt>Added:</dt><dd><time datetime="{html.escape(record["registered_at"], quote=True)}">'
            + f'{shown_time(added)}</time></dd></dl>'
            + (f'<div class="image-pair" data-image-zoom-group>{pictures}</div>' if pair else pictures)
            + ''.join(question_html(question, open_questions) for question in questions)
            + _answer_form(record["id"], image_token, round_id, feedback_rows,
                           receiver=answer_receiver, question_receiver=receiver, routes=routes)
            + '</article>')


def _linked_image_keeper(record: image_store.ImageReference, identity: str) -> staff.StaffId:
    return staff.StaffId(record["list_keeper"]) if "list_keeper" in record else the_list.image_list_folder_keeper(identity)


class ImageListReading(Enum):
    UNLINKED = "the picture has no List link"
    UNAVAILABLE = "the linked List record is unreadable"


class ImageListRecords:
    """Read each linked List record once during a page render."""

    def __init__(self) -> None:
        self.keepers: dict[str, staff.StaffId | Literal[ImageListReading.UNAVAILABLE]] = {}
        self.items: dict[tuple[staff.StaffId, str], the_list.ListItem | Literal[ImageListReading.UNAVAILABLE]] = {}

    def read(self, record: image_store.ImageReference, identity: str
             ) -> the_list.ListItem | Literal[ImageListReading.UNAVAILABLE]:
        if "list_keeper" in record:
            keeper = staff.StaffId(record["list_keeper"])
        else:
            if identity not in self.keepers:
                try:
                    self.keepers[identity] = the_list.image_list_folder_keeper(identity)
                except (the_list.ListError, OSError) as error:
                    print(f"review-links image {identity}: {error}", file=sys.stderr)
                    self.keepers[identity] = ImageListReading.UNAVAILABLE
            keeper = self.keepers[identity]
        if keeper is ImageListReading.UNAVAILABLE:
            return keeper
        key = (keeper, identity)
        if key not in self.items:
            try:
                self.items[key] = the_list.load(keeper, identity)
            except (the_list.ListError, OSError) as error:
                print(f"review-links image {identity}: {error}", file=sys.stderr)
                self.items[key] = ImageListReading.UNAVAILABLE
        return self.items[key]


def answer_recipients(owner: staff.StaffId, producer: staff.StaffId) -> tuple[staff.StaffId, ...]:
    return tuple(dict.fromkeys((owner, producer)))


def pending_answer_recipients(answer: image_store.ImageAnswer, *,
                              expected: tuple[staff.StaffId, ...] = ()) -> tuple[staff.StaffId, ...]:
    """Return the recipients who still need a send."""
    return tuple(staff.StaffId(identity) for identity in (answer["recipients"] or expected)
                 if identity not in answer["confirmed"] and identity not in answer.get("pause_holds", []))


@dataclass(frozen=True)
class ImageAnswerSnapshot:
    directory: Path
    saved: dict[str, image_store.ImageAnswers]

    @classmethod
    def read(cls, directory: Path, current: list[image_store.ImageRecord], deleted: set[str],
             held: frozenset[str], unavailable: set[str]) -> ImageAnswerSnapshot:
        saved: dict[str, image_store.ImageAnswers] = {}
        for identity in sorted(deleted - held):
            try:
                saved[identity] = image_store.read_answers(directory, identity)
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links images: {error}", file=sys.stderr)
                unavailable.add(f'answers for image {identity}')
        for record in current:
            identity = record["id"]
            if identity in deleted or identity in held:
                continue
            try:
                saved[identity] = _image_answers(directory, record)
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links image {identity}: {error}", file=sys.stderr)
        return cls(directory, saved)


def pause_location(answer: image_store.ImageAnswer, recipient: str, local: str) -> review_hold.PauseLocation:
    host = answer.get("pause_hosts", {}).get(recipient)
    if not host:
        return review_hold.UnknownPauseLocation()
    if host == local:
        return review_hold.LocalPauseHold()
    return review_hold.PeerPauseHold(host)


class ImagePauseReceipts:
    """Check pause receipts in a worker and save confirmed deliveries."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self.worker: threading.Thread | None = None

    def check(self, snapshot: ImageAnswerSnapshot) -> None:
        pending = {
            identity: {key: answer for key, answer in image["attempts"].items() if has_active_pause_hold(answer)}
            for identity, image in snapshot.saved.items()
            if any(has_active_pause_hold(answer) for answer in image["attempts"].values())
        }
        if not pending:
            return
        with self._lock:
            if self.worker is not None and self.worker.is_alive():
                return
            self.worker = threading.Thread(target=self._settle, args=(snapshot.directory, pending),
                                           name="mockups-pause-receipts", daemon=True)
            self.worker.start()

    def _settle(self, directory: Path, pending: dict[str, dict[str, image_store.ImageAnswer]]) -> None:
        from scripts.message import send

        try:
            local = machines.this_machine()
            peer = machines.other_machine()
            by_host: dict[str, set[review_hold.PauseReviewDelivery]] = {}
            for attempts in pending.values():
                for key, answer in attempts.items():
                    for recipient in set(answer.get("pause_holds", ())) - set(answer["confirmed"]):
                        delivery = review_hold.PauseReviewDelivery(recipient, key.partition("/")[0])
                        location = pause_location(answer, recipient, local)
                        for host in receipt_hosts(location, local, peer):
                            by_host.setdefault(host, set()).add(delivery)
            for host, deliveries in sorted(by_host.items(), key=lambda row: row[0] != local):
                if host == local:
                    released = review_hold.released_pause_reviews(deliveries, review_hold.message_state_directory())
                else:
                    released = send.released_pause_reviews_on(host, deliveries)
                if released:
                    record_released_holds(directory, pending, host, released, local, peer)
        except (OSError, ValueError, RecursionError) as error:
            print(f"review-links images: {error}", file=sys.stderr)


def receipt_hosts(location: review_hold.PauseLocation, local: str, peer: str) -> tuple[str, ...]:
    if isinstance(location, review_hold.LocalPauseHold):
        return (local,)
    if isinstance(location, review_hold.PeerPauseHold):
        return (location.alias,)
    return local, peer


def record_released_holds(directory: Path, pending: dict[str, dict[str, image_store.ImageAnswer]],
                          host: str, released: set[review_hold.PauseReviewDelivery],
                          local: str, peer: str) -> None:
    if not directory.is_dir():
        return
    with file_lock.exclusive(directory / LOCK):
        for identity, attempts in pending.items():
            try:
                current = image_store.read_answers(directory, identity)
                changed = False
                for key in attempts.keys() & current["attempts"].keys():
                    answer = current["attempts"][key]
                    added = [recipient for recipient in answer.get("pause_holds", ())
                             if recipient not in answer["confirmed"]
                             and review_hold.PauseReviewDelivery(recipient, key.partition("/")[0]) in released
                             and host in receipt_hosts(pause_location(answer, recipient, local), local, peer)]
                    if added:
                        answer["confirmed"].extend(added)
                        changed = True
                if changed:
                    image_store.write_answers(directory, current)
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links image {identity}: {error}", file=sys.stderr)


def has_active_pause_hold(answer: image_store.ImageAnswer) -> bool:
    return any(recipient not in answer["confirmed"] for recipient in answer.get("pause_holds", ()))


def answer_delivery_lines(members: staff.StaffSnapshot, answer: image_store.ImageAnswer) -> str:
    """Show the send result for each receiver."""
    holds = answer.get("pause_holds", [])
    lines: list[str] = []
    for identity in answer["recipients"]:
        name = _recipient_name(members, identity)
        if identity in answer["confirmed"]:
            state = "got it"
        elif identity in holds:
            state = "held while paused; gets your words after resume"
        else:
            state = "not sent yet"
        lines.append(f"<li>{html.escape(name)}: {state}</li>")
    return '<ul class="image-answer-delivery">' + "".join(lines) + "</ul>" if lines else ""


def _recipient_attributes(recipients: tuple[staff.StaffId, ...]) -> str:
    return f' data-image-answer-recipients="{html.escape(json.dumps(recipients), quote=True)}"'


@dataclass(frozen=True)
class ImageAnswerRoute:
    recipients: tuple[staff.StaffId, ...]
    receiver: page_frame.SendReceiver

    @classmethod
    def resolve(cls, members: staff.StaffSnapshot, recipients: tuple[staff.StaffId, ...]) -> ImageAnswerRoute:
        if not recipients:
            return cls(recipients, page_frame.SendWithoutName.SAVE_ONLY)
        return cls(recipients, change_browser.receiver_names(members, recipients))


def _draft_attribute(value: str) -> str:
    """Keep draft paths out of the markup and preserve the browser value."""
    return html.escape(value, quote=True).replace("/", "&#47;")


def image_answer_controls(record: image_store.ImageRecord, members: staff.StaffSnapshot,
                          answers: ImageAnswerSnapshot | None, list_records: ImageListRecords | None,
                          image_token: str, confirmed: ConfirmedDrafts | None
                          ) -> tuple[page_frame.SendReceiver, str]:
    """Render the current route and the pending recipients of saved answers."""
    owner = staff.StaffId(record["owner"])
    item = ((list_records or ImageListRecords()).read(record, record["list_item"]) if "list_item" in record
            else ImageListReading.UNLINKED)
    producer = item.producer if isinstance(item, the_list.ListItem) else owner
    if answers is None and item is ImageListReading.UNLINKED:
        return change_browser.receiver_names(members, (owner,)), ""

    def route(producer: staff.StaffId, recipients: tuple[staff.StaffId, ...], match: str = ""
              ) -> tuple[page_frame.SendReceiver, str]:
        receiver = ImageAnswerRoute.resolve(members, recipients).receiver
        control = page_frame.send_control("", receiver, show_receiver=True)
        return receiver, (f'<template data-image-answer-route="{html.escape(producer, quote=True)}"'
                          + control.attributes + match + _recipient_attributes(recipients) + '></template>')

    if item is ImageListReading.UNAVAILABLE:
        receiver = page_frame.SendWithoutName.UNAVAILABLE
        current = f'<template data-image-answer-route=""{_recipient_attributes(())}></template>'
    else:
        receiver, current = route(producer, answer_recipients(owner, producer))
    if answers is None or (saved := answers.saved.get(record["id"])) is None:
        return receiver, current
    folder = answers.directory / record["id"]
    routes = [current]
    for key, attempt in saved["attempts"].items():
        recipients = attempt["recipients"]
        if not recipients and item is ImageListReading.UNAVAILABLE:
            continue
        delivery_key = key.partition("/")[0]
        saved_producer = (staff.StaffId(recipients[-1]) if recipients else
                          the_list.image_answer_producer(item, delivery_key) if isinstance(item, the_list.ListItem) else producer)
        pending = pending_answer_recipients(attempt, expected=answer_recipients(owner, saved_producer))
        draft = saved_answer_draft(folder, saved, key, attempt)
        if draft is not None:
            if recipients and not pending and confirmed is not None:
                confirmed.setdefault(image_token, []).append((draft.action, draft.round_id, draft.words))
            match = (f' data-answer-action="{draft.action}" data-answer-round="{draft.round_id}"'
                     + f' data-answer-words="{_draft_attribute(draft.words)}"')
            routes.append(route(saved_producer, pending, match)[1])
        if pending or attempt.get("pause_holds"):
            routes.append(answer_delivery_lines(members, attempt))
    return receiver, ''.join(routes)


def saved_answer_draft(folder: Path, saved: image_store.ImageAnswers, key: str,
                       attempt: image_store.ImageAnswer) -> _AnswerDraft | None:
    heading, _, words = attempt.get("words", "").partition("\n")
    delivery_key, separator, submitted_round = key.partition("/")
    for action, label in ANSWERS.items():
        if heading == f"Image {saved['id']}: {label}":
            rounds = (submitted_round,) if separator else (feedback_round(set(attempt["answered"])), None)
            for round_id in rounds:
                draft = _AnswerDraft(action, words, round_id)
                if draft.key(folder, saved["registered_at"]) == delivery_key:
                    return draft
    return None


type ConfirmedDrafts = dict[str, list[tuple[str, str | None, str]]]


def _pending_answer_cards(token: str, members: staff.StaffSnapshot, list_records: ImageListRecords,
                          answers: ImageAnswerSnapshot, deleted: set[str], closed: set[str]) -> list[str]:
    cards: list[str] = []
    for identity in sorted(deleted):
        saved = answers.saved.get(identity)
        if saved is None:
            continue
        removed = f"Removed picture {identity}"
        image_token = request_token(token, identity)
        heading = saved.get("heading")
        details = (_card_heading(heading) + f'<p>{removed}</p>' if heading is not None
                   else _card_heading({"title": removed, "look_for": []}))
        attempts: list[str] = []
        for key, answer in saved["attempts"].items():
            pending = pending_answer_recipients(answer)
            if answer["recipients"] and not pending and not has_active_pause_hold(answer):
                continue
            if answer["recipients"]:
                receiver = ImageAnswerRoute.resolve(members, pending).receiver
            elif "list_item" in saved:
                item = list_records.read(saved, saved["list_item"])
                receiver = page_frame.SendWithoutName.UNAVAILABLE
                if isinstance(item, the_list.ListItem):
                    producer = the_list.image_answer_producer(item, key.partition("/")[0])
                    recipients = answer_recipients(staff.StaffId(saved["owner"]), producer)
                    pending = pending_answer_recipients(answer, expected=recipients)
                    receiver = ImageAnswerRoute.resolve(members, pending).receiver
            else:
                pending = pending_answer_recipients(answer, expected=(staff.StaffId(saved["owner"]),))
                receiver = ImageAnswerRoute.resolve(members, pending).receiver
            words = pasted_image.words_html(answer.get("words", answer["message"]),
                                            paragraph_class="image-answer-words")
            outcome = ('<div data-saved-image-answer>' + words
                       + answer_delivery_lines(members, answer))
            if pending or not answer["recipients"]:
                retry = page_frame.send_button("Retry", receiver, 'type="submit" name="action" value="retry"'
                                               + _recipient_attributes(pending))
                outcome += ('<form method="post" data-image-form>'
                            + f'<input type="hidden" name="image" value="{identity}">'
                            + f'<input type="hidden" name="token" value="{image_token}">'
                            + f'<input type="hidden" name="retry_key" value="{html.escape(key, quote=True)}">'
                            + '<span role="status" data-image-status>Not sent yet</span>'
                            + f'<div>{retry}</div></form>')
            attempts.append(outcome + '</div>')
        if attempts:
            closed.add(identity)
            cards.append(f'<article data-removed-image="{identity}">{details}{"".join(attempts)}</article>')
    return cards


def held_images(token: str, bodies: tuple[bytes, ...]) -> frozenset[str]:
    held: set[str] = set()
    for body in bodies:
        try:
            identity, _, _ = image_form(body.decode("utf-8"), token)
        except ValueError:
            continue
        held.add(identity)
    return frozenset(held)


def render(status: change_page.DeliveryStatus, *, held_bodies: Callable[[], tuple[bytes, ...]] | None = None,
           handled_answers: Callable[[int], tuple[str, ...]] | None = None,
           draft_references: tuple[str, ...] = (),
           pause_receipts: ImagePauseReceipts | None = None) -> bytes:
    sequence = page_frame.next_snapshot_sequence()
    handled = handled_answers(sequence) if handled_answers is not None else ()
    started, read_at = time.perf_counter(), time.time()
    root = status.root
    token = console_token(root)
    held = held_images(token, held_bodies() if held_bodies is not None else ())
    members = staff.snapshot()
    names = staff_names.StaffNames(members)
    settings = conf.read("review_links")
    rows = settings.whole("feedback_rows")
    card_motion = page_frame.CardMotion.read(settings)
    waiting: list[str] = []
    confirmed: ConfirmedDrafts = {}
    cards: list[str] = []
    list_records = ImageListRecords()
    directory = images_root(root)
    unavailable: set[str] = set()
    current = records(root, unavailable=unavailable)
    registration_snapshot = ""
    if not unavailable:
        registered_tokens = " ".join(request_token(token, record["id"]) for record in current)
        registration_snapshot = f' data-registered-image-tokens="{registered_tokens}"'
    deleted: set[str]
    try:
        deleted = set(image_store.deleted_answer_ids(directory))
    except (OSError, ValueError):
        unavailable.add('removed image answers')
        deleted = set()
    closed: set[str] = set()
    for reference in draft_references:
        identity, _, signature = reference.partition(".")
        if identity in deleted and signature.isascii() and hmac.compare_digest(signature, request_token(token, identity)):
            closed.add(identity)
    request_timeout = settings.whole("page_request_timeout_seconds")
    answers = ImageAnswerSnapshot.read(directory, current, deleted, held, unavailable)
    if pause_receipts is not None:
        pause_receipts.check(answers)
    for record in current:
        identity = record["id"]
        if identity in held or identity in deleted:
            continue
        try:
            review = image_review(status, record)
            if review.visible():
                cards.append(card(record, token, members, rows, names, open_questions=review.open_questions,
                                  answers=answers, list_records=list_records, confirmed=confirmed))
            else:
                if review.open_questions:
                    waiting.append(identity)
                else:
                    closed.add(identity)
                    saved = answers.saved.get(identity)
                    if saved is not None:
                        handoffs = [
                            pasted_image.words_html(answer.get("words", answer["message"]),
                                                    paragraph_class="image-answer-words")
                            + answer_delivery_lines(members, answer)
                            for answer in saved["attempts"].values() if answer.get("pause_holds")]
                        if handoffs:
                            cards.append('<article>' + _card_heading(record) + "".join(handoffs) + '</article>')
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            unavailable.add(f'image {identity}')
    cards.extend(_pending_answer_cards(token, members, list_records, answers, deleted, closed))
    saved_drafts: ConfirmedDrafts = {}
    for identity in closed:
        saved = answers.saved.get(identity)
        if saved is None:
            continue
        for key, attempt in saved["attempts"].items():
            handed_over = bool(attempt["recipients"]) and not pending_answer_recipients(attempt)
            if identity not in deleted and not handed_over:
                continue
            draft = saved_answer_draft(directory / identity, saved, key, attempt)
            if draft is not None:
                proof = confirmed if handed_over else saved_drafts
                proof.setdefault(request_token(token, identity), []).append((draft.action, draft.round_id, draft.words))
    read_status = ('<p role="status">Unavailable sources · ' + html.escape(', '.join(sorted(unavailable)))
                   + '. <button type="button" data-retry-image-read>Retry</button></p>') if unavailable else ''
    refresh_seconds = settings.number("page_refresh_seconds")
    waiting_text = page_frame.QUESTION_WAITING.format(owner_role="owner")
    content = (STYLE + page_frame.title("Mockups", "images", SCRIPT_VERSION)
               + page_frame.action_failure("image-action-failure")
               + '<section data-image-draft-notices hidden aria-label="Draft notices"></section>'
               + f'<p hidden data-image-waiting role="status">{waiting_text}</p>'
               + '<div data-image-layout><nav data-image-groups data-page-top-offset aria-label="Image groups"></nav>'
               + f'<div><div data-images data-refresh-seconds="{refresh_seconds}"'
               + f' data-handled-answers="{" ".join(handled)}"'
               + f' {card_motion.attributes()} data-request-timeout-seconds="{request_timeout}"'
               + registration_snapshot
               + f' data-closed-drafts="{" ".join(sorted(request_token(token, identity) for identity in closed))}"'
               + f' data-saved-drafts="{_draft_attribute(json.dumps(saved_drafts))}"'
               + f' data-confirmed-drafts="{_draft_attribute(json.dumps(confirmed))}"'
               + f' data-waiting-images="{" ".join(waiting)}">'
               + f'{read_status}{"".join(cards)}</div><p hidden data-empty></p></div></div>'
               + '<noscript>Enable JavaScript to answer on an image.</noscript>'
               + f'<script>{SCRIPT}</script>')
    document = pasted_image.with_assets(change_page.document(content, "Mockups"), read_settings=lambda: settings)
    return page_frame.rendered(document, started, read_at, sequence=sequence)


def image_form(body: str, token: str) -> tuple[str, str, dict[str, list[str]]]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    # A page loaded before Send feedback existed posts only the image and its token, which means delete.
    if not {"image", "token"} <= set(fields) <= {
            "image", "token", "feedback", "action", "feedback_round", "retry_key", "producer", "recipients", "receiver"} or any(
            len(value) != 1 for value in fields.values()):
        raise question_record.AnswerRefused("use the form on this page")
    identity = fields["image"][0]
    if not image_store.IDENTITY.fullmatch(identity):
        raise question_record.AnswerRefused("not an image id")
    expected = request_token(token, identity)
    if not secrets.compare_digest(fields["token"][0].encode(), expected.encode()):
        raise question_record.AnswerRefused("the image token does not match this page")
    action = fields.get("action", ["delete"])[0]
    if action == "not approved":
        # A card loaded before I21 can still show the removed button.
        raise question_record.AnswerRefused("Not Approved was removed. Use Send Feedback.")
    if (action not in ACTIONS or ("producer" in fields and action not in ANSWERS)
            or ({"recipients", "receiver"} & fields.keys() and action != "retry" and action not in ANSWERS)):
        raise question_record.AnswerRefused("use the form on this page")
    return identity, action, fields


def submit(root: Path, body: str, status: change_page.DeliveryStatus
           ) -> change_page.MessageDelivery | change_page.NoMessageDelivery | ImageAnswerSent:
    """Save a question, send an answer, or delete the picture."""
    identity, action, fields = image_form(body, console_token(root))
    shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading = ImageRecipientReading.CURRENT
    if "recipients" in fields:
        recipients = cast(object, json.loads(fields["recipients"][0]))
        if not isinstance(recipients, list) or not all(
                isinstance(recipient, str) for recipient in cast(list[object], recipients)):
            raise question_record.AnswerRefused("use the form on this page")
        shown_recipients = tuple(staff.StaffId(recipient) for recipient in cast(list[str], recipients))
    shown_receiver = fields["receiver"][0] if "receiver" in fields else ImageRecipientReading.CURRENT
    if action == "retry":
        required = {"image", "token", "action", "retry_key"}
        if not required <= fields.keys() <= required | {"recipients", "receiver"} or not fields["retry_key"][0]:
            raise question_record.AnswerRefused("use the Retry button on this page")
        return send_answer(root, identity, action, "", retry_key=fields["retry_key"][0],
                           shown_recipients=shown_recipients, shown_receiver=shown_receiver)
    if "retry_key" in fields:
        raise question_record.AnswerRefused("use the form on this page")
    if action == 'question':
        return ask_question(root, identity, fields.get('feedback', [''])[0], status)
    if action in ANSWERS:
        round_id = fields["feedback_round"][0] if "feedback_round" in fields else None
        producer = staff.StaffId(fields["producer"][0]) if "producer" in fields else ImageRecipientReading.CURRENT
        return send_answer(root, identity, action, fields.get("feedback", [""])[0].strip(), round_id=round_id,
                           shown_producer=producer, shown_recipients=shown_recipients, shown_receiver=shown_receiver)
    try:
        delete(root, identity)
    except ValueError as error:
        raise question_record.AnswerRefused(str(error)) from error
    return change_page.NoMessageDelivery()


def ask_question(root: Path, identity: str, words: str, status: change_page.DeliveryStatus
                 ) -> change_page.MessageDelivery:
    store = image_store.ImageQuestionStore(images_root(root))
    folder = store.folder(identity)
    record = image_store.read_record(folder)
    target = change_page.image_question_target(folder / image_store.RECORD, record)
    return page_question.ask(store, target, words, status)


class ImageReplyStore(image_store.ImageQuestionStore):
    @override
    def set_answer(self, item: str, question_id: str, answer: question_record.Answer) -> None:
        console_text.require(answer.text, "reply", identity=f"image/{item}/{question_id}",
                             refusal=question_record.AnswerRefused)
        super().set_answer(item, question_id, answer)


def answer_question(root: Path, identity: str, question_id: str, text: str) -> None:
    result = page_question.answer(ImageReplyStore(images_root(root)), identity, question_id, text)
    if isinstance(result, page_question.AnswerRefused):
        raise question_record.AnswerRefused(result.reason)
    file_exchange = cast(Callable[[Path, str], None],
                         import_module("scripts.review_links.answer_sources").file_saved_picture)
    file_exchange(root, identity)


def answer_message(record: image_store.ImageRecord, answer: str, feedback: str) -> str:
    """Build the answer for a current picture."""
    origin = f"http://{review_link.link_host()}:{conf.read('review_links').whole('server_port')}"
    return "\n".join((
        ANSWER_PREFIX + ANSWERS[answer],
        *((f"Feedback: {feedback}",) if feedback else ()),
        *(f"{label or 'Image'}: {origin}{image_path(record, file)}" for label, file in shown_files(record)),
        f"Title: {record['title']}", *image_store.look_for_message_lines(record), f"For: {record['subject']}",
        *((f"List item: {record['list_item']}",) if "list_item" in record else ()),
        *((NEW_PICTURE_REQUEST,) if answer == "feedback" else ()),
        "After you act on it, delete the image: "
        + f"~/.claude/scripts/lib/py ~/.claude/scripts/review_links/images.py delete --id {record['id']}"))


def answered_question_ids(record: image_store.ImageRecord) -> set[str]:
    return {question["question_id"] for question in record.get("questions", []) if question["answer"] is not None}


def feedback_round(answered: set[str]) -> str:
    return hashlib.sha256("\n".join(sorted(answered)).encode()).hexdigest()


def _image_answers(directory: Path, record: image_store.ImageRecord) -> image_store.ImageAnswers:
    try:
        answers = image_store.read_answers(directory, record["id"])
    except FileNotFoundError:
        return image_store.new_answers(record)
    if answers["registered_at"] != record["registered_at"] or answers["owner"] != record["owner"]:
        raise ValueError("This picture has a different registration.")
    answers["heading"] = {"title": record["title"], "look_for": record["look_for"]}
    return answers


def _picture_answer(directory: Path, identity: str, answer: str, feedback: str, round_id: str | None,
                    retry_key: str | None, shown_producer: staff.StaffId | ImageRecipientReading,
                    shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading,
                    shown_receiver: str | ImageRecipientReading
                    ) -> tuple[str, image_store.ImageAnswers, ImageAnswerRoute]:
    """Save the words and the List recipient before the first send."""
    folder = directory / identity
    try:
        record = image_store.read_record(folder)
    except FileNotFoundError:
        record = None
    if record is None:
        try:
            saved = image_store.read_answers(directory, identity)
        except FileNotFoundError as error:
            raise question_record.AnswerRefused(f"no image {identity}") from error
        if "replaced_by" in saved and retry_key is None:
            raise question_record.AnswerRefused(
                f"Image {identity} was replaced by a newer copy, {saved['replaced_by']}. Check the new picture.")
    else:
        saved = _image_answers(directory, record)

    attempts = saved["attempts"]
    words = ""
    if retry_key is not None:
        if record is not None or retry_key not in attempts:
            raise question_record.AnswerRefused("no saved answer for this removed picture")
        key = retry_key
    else:
        delivery_key = _AnswerDraft(answer, feedback, round_id).key(folder, saved["registered_at"])
        # A removed picture has no question history. Keep the submitted round in the receipt key.
        receipt_key = f"{delivery_key}/{round_id}" if round_id is not None else delivery_key
        key = receipt_key if receipt_key in attempts or (delivery_key not in attempts and record is None) else delivery_key
        words = f"Image {identity}: {ANSWERS[answer]}"
        if feedback:
            words += "\n" + feedback
    new_attempt = key not in attempts
    if new_attempt:
        previous: set[str] = set()
        if record is None:
            message = ANSWER_PREFIX + ANSWERS[answer] + f"\nPicture {identity} was removed."
            if feedback:
                message += "\nFeedback: " + feedback
            if "list_item" in saved:
                message += "\nList item: " + saved["list_item"]
            if answer == "feedback":
                message += "\n" + NEW_PICTURE_REQUEST
        else:
            # Keep the original question round when a request started before the store moved.
            legacy = folder / (".review-link-feedback-" + key.removeprefix("review:"))
            try:
                previous = set(legacy.read_text(encoding="utf-8").splitlines())
            except FileNotFoundError:
                previous = answered_question_ids(record)
                if round_id is not None and round_id != feedback_round(previous):
                    raise question_record.AnswerRefused("The image has a new answer. Review the answer and try again.") from None
            message = answer_message(record, answer, feedback)
        attempts[key] = {"message": message, "words": words, "answered": sorted(previous),
                         "recipients": [], "confirmed": []}
    else:
        atomic_file.sync_folder(directory)

    legacy_form = (shown_producer is ImageRecipientReading.CURRENT and shown_recipients is ImageRecipientReading.CURRENT
                   and shown_receiver is ImageRecipientReading.CURRENT)
    if new_attempt and legacy_form:
        image_store.write_answers(directory, saved)

    attempt = attempts[key]
    owner = staff.StaffId(saved["owner"])
    route: ImageAnswerRoute | ImageRecipientReading = ImageRecipientReading.CURRENT

    def prepare(producer: staff.StaffId) -> None:
        nonlocal route
        pending = pending_answer_recipients(attempt, expected=answer_recipients(owner, producer))
        route = ImageAnswerRoute.resolve(staff.snapshot(), pending)
        if shown_producer is not ImageRecipientReading.CURRENT and shown_producer != producer:
            raise question_record.AnswerRefused("The List producer changed. Check the picture and try again.")
        if ((shown_recipients is not ImageRecipientReading.CURRENT and shown_recipients != route.recipients)
                or (shown_receiver is not ImageRecipientReading.CURRENT
                    and shown_receiver != change_browser.receiver_field(route.receiver))):
            raise question_record.AnswerRefused("The receivers changed. Check the picture and try again.")
        if new_attempt and not legacy_form:
            image_store.write_answers(directory, saved)

    if not attempt["recipients"]:
        producer = owner
        if "list_item" in saved:
            item = saved["list_item"]
            # Older attempts have the complete message in place of the List words.
            words = attempt.get("words", words or attempt["message"])
            approved = attempt["message"].partition("\n")[0] == ANSWER_PREFIX + ANSWERS["approved"]
            try:
                keeper = _linked_image_keeper(saved, item)
                producer = the_list.save_image_answer(keeper, item, key.partition("/")[0], words, image_id=identity,
                                                      approved=approved, prepare=prepare)
            except (the_list.ListError, OSError) as error:
                raise AnswerNotSent(f"Could not save the answer on {item}: {error}. Try again.") from error
            saved["list_keeper"] = keeper
        else:
            prepare(producer)
        attempt["recipients"] = list(answer_recipients(owner, producer))
        image_store.write_answers(directory, saved)
    else:
        prepare(staff.StaffId(attempt["recipients"][-1]))
    assert isinstance(route, ImageAnswerRoute)
    return key, saved, route


def _recipient_name(members: staff.StaffSnapshot, identity: str) -> str:
    return members.page_name(identity)


def send_answer(root: Path, identity: str, answer: str, feedback: str, *, round_id: str | None = None,
                retry_key: str | None = None,
                shown_producer: staff.StaffId | ImageRecipientReading = ImageRecipientReading.CURRENT,
                shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading = ImageRecipientReading.CURRENT,
                shown_receiver: str | ImageRecipientReading = ImageRecipientReading.CURRENT
                ) -> ImageAnswerSent:
    """Send the answer to each receiver that still needs it."""
    if not image_store.IDENTITY.fullmatch(identity):
        raise question_record.AnswerRefused("not an image id")
    if answer == "feedback" and not feedback:
        raise question_record.AnswerRefused("enter feedback")
    directory = images_root(root)
    lock = directory / LOCK
    folder = directory / identity
    if not directory.is_dir():
        raise question_record.AnswerRefused(f"no image {identity}")
    with file_lock.exclusive(lock):
        try:
            key, saved, route = _picture_answer(directory, identity, answer, feedback, round_id, retry_key,
                                                shown_producer, shown_recipients, shown_receiver)
        except OSError as error:
            raise AnswerNotSent(f"Could not save the picture answer: {error}. Try again.") from error
    attempt = saved["attempts"][key]
    delivery_key = key.partition("/")[0]
    remaining = route.recipients
    failures: list[change_page.DeliveryFailure] = []
    paused: dict[staff.StaffId, review_hold.PauseLocation] = {}
    if remaining:
        settings = conf.read("review_links")
        failures = change_page.send_with_retries(
            SENDER, remaining, attempt["message"], settings.whole("delivery_tries"),
            settings.number("delivery_pause_seconds"), key=delivery_key, confirm=True, paused_recipients=paused)
    failed = {failure.recipient for failure in failures}
    with file_lock.exclusive(lock):
        current = image_store.read_answers(directory, identity)
        delivery = current["attempts"][key]
        confirmed = sorted(set(delivery["confirmed"]) | (set(remaining) - failed - paused.keys()))
        holds = sorted(set(delivery.get("pause_holds", [])) | paused.keys())
        hosts = dict(delivery.get("pause_hosts", {}))
        if paused:
            local = machines.this_machine()
            for recipient, location in paused.items():
                if isinstance(location, review_hold.PeerPauseHold):
                    hosts[recipient] = location.alias
                elif isinstance(location, review_hold.LocalPauseHold):
                    hosts[recipient] = local
        if (delivery["confirmed"] != confirmed or delivery.get("pause_holds", []) != holds
                or delivery.get("pause_hosts", {}) != hosts):
            delivery["confirmed"] = confirmed
            if holds:
                delivery["pause_holds"] = holds
            if hosts:
                delivery["pause_hosts"] = hosts
            image_store.write_answers(directory, current)
        missing = set(pending_answer_recipients(delivery))
        if not missing:
            try:
                record = image_store.read_record(folder)
            except FileNotFoundError:
                return ImageAnswerSent()
            if (record["registered_at"] == saved["registered_at"] and record["owner"] == saved["owner"]
                    and "feedback_at" not in record and not answered_question_ids(record) - set(delivery["answered"])):
                record["feedback_at"] = datetime.now(UTC).isoformat(timespec="seconds")
                image_store.write_record(folder, record)
            return ImageAnswerSent()
    members = staff.snapshot()
    reasons = [f"{_recipient_name(members, failure.recipient)} did not get the message ({failure.error})."
               for failure in failures if isinstance(failure.recipient, str) and failure.recipient in missing]
    raise AnswerNotSent(" ".join((*reasons, "Try again.")))


# The group index is as wide as its cells need above 900px, so no name or time wraps.
# At 1108px and wider, the page fills the frame inside its 32px gutters, and the image
# column keeps its full 680px while the index is 300px or narrower. 1108 = 32 + 300 + 64 + 680 + 32.
# There a single card keeps 680px, and a pair card takes up to two of them: 1376 = 680 + 16 + 680.
# A pair stacks, before on top, when its card is narrower than 600px.
STYLE = """<style>[hidden]{display:none!important}
[data-images] article{padding:24px 0;border-top:1px solid #8886}[data-images] article:first-child{border-top:0;padding-top:8px}
[data-images] img{display:block;max-width:100%;height:auto;border:1px solid #8886;border-radius:6px}
[data-images] article{container-type:inline-size}
.image-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;align-items:start}
.image-pair figure{margin:0}.image-pair figcaption{margin:0 0 6px;font-weight:600}
@container (max-width:599px){.image-pair{grid-template-columns:minmax(0,1fr)}}
.image-title{margin:0 0 8px;font:inherit;white-space:pre-line;overflow-wrap:anywhere}
.image-look-for{margin:0 0 12px;padding-inline-start:1.4em;color:var(--ink-2);font-size:.9rem}
.image-details{display:grid;grid-template-columns:max-content 1fr;column-gap:1ch;margin:0 0 12px;font:14px/1.45 ui-monospace,monospace;opacity:.8}
.image-details dt{white-space:pre}.image-details dd{margin:0}
[data-images] form{display:grid;gap:8px;margin-top:12px}
[data-images] textarea,[data-image-draft-notices] textarea{font:inherit;width:100%;box-sizing:border-box;color:CanvasText;background:Canvas}
[data-image-draft-notices]{max-width:680px;margin-bottom:24px}
[data-image-draft-notice] button{display:block}
[data-image-form] .review-actions button{margin:0}
.page-question p,.image-answer-words{white-space:pre-wrap;overflow-wrap:anywhere}
@media (max-width:480px){[data-image-form] .review-actions button{font-size:15px;padding:6px 8px}}
[data-image-layout]{display:grid;grid-template-columns:max-content minmax(0,680px);gap:32px;align-items:start}
[data-image-layout]>div{grid-column:2}
[data-image-groups]{position:sticky;
top:calc(var(--page-top-height,0px) + 16px);
max-height:calc(100vh - 32px - var(--page-top-height,0px));overflow:auto;display:grid;
grid-template-columns:repeat(3,max-content);font-size:14px;border:1px solid #8886;border-radius:8px;white-space:nowrap}
[data-image-groups] a{grid-column:1/-1;display:grid;grid-template-columns:subgrid;cursor:pointer;
color:inherit;text-decoration:none;overflow-wrap:anywhere}
[data-image-groups] a+a{border-top:1px solid #8884}
[data-image-groups] span{padding:6px 10px}[data-image-groups] span+span{border-left:1px solid #8884}
[data-image-groups] a:hover,[data-image-groups] a:focus-visible{background:#8883;outline:none}
[data-image-groups] .group-count{text-align:right;font-variant-numeric:tabular-nums}
@media (max-width:900px){[data-image-layout]{display:block}
[data-image-groups]{position:static;max-height:none;margin-bottom:16px;grid-template-columns:minmax(0,1fr) max-content max-content;white-space:normal}}
@media (min-width:1108px){
[data-image-layout]{grid-template-columns:max-content minmax(0,1fr);column-gap:64px}
[data-image-layout]>div{width:100%;max-width:1376px;justify-self:center}
[data-images] article:not(.pair),[data-empty]{max-width:680px;margin-inline:auto}}
.image-sequence{display:grid;gap:10px;outline:none}
.image-sequence:focus-visible{outline:2px solid var(--accent);outline-offset:6px;border-radius:6px}
.sequence-bar{display:flex;align-items:center;gap:10px;min-width:0;font-size:14px}
.sequence-bar button{display:grid;place-items:center;flex:none;width:32px;height:32px;margin:0;padding:0;
border:1px solid #8886;border-radius:6px;background:transparent;color:inherit;font-size:18px;line-height:1;cursor:pointer}
.sequence-bar button:disabled{opacity:.35;cursor:default}
.sequence-place{font-weight:600;font-variant-numeric:tabular-nums;white-space:nowrap}
.sequence-name{min-width:0;color:var(--ink-2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.sequence-hint{margin-left:auto;color:var(--ink-2);font-size:12px;white-space:nowrap}
.sequence-hint kbd{display:inline-block;min-width:18px;padding:1px 5px;border:1px solid #8886;border-radius:4px;
font:12px ui-monospace,monospace;text-align:center}
@media (pointer:coarse){.sequence-hint{display:none}}
@container (max-width:479px){.sequence-hint{display:none}}
.sequence-strip{display:flex;gap:8px;margin:0;padding:2px;list-style:none;overflow-x:auto}
.sequence-strip li{flex:none}
.sequence-strip button{display:block;width:104px;margin:0;padding:0;border:2px solid transparent;border-radius:5px;
background:none;cursor:pointer;opacity:.6}
.sequence-strip button[aria-current=true]{border-color:var(--accent);opacity:1}
[data-images] .sequence-strip img{border:0;border-radius:3px}
</style>"""

SCRIPT = (page_frame.REFRESH_SCRIPT + page_frame.CARD_SUBMIT_SCRIPT + page_frame.MOTION_SCRIPT
          + page_frame.ACTION_STATUS_SCRIPT) + r"""(() => {
const empty = document.querySelector('[data-empty]');
const actionFailure = document.getElementById('image-action-failure');
const draftNotices = document.querySelector('[data-image-draft-notices]');
const groups = document.querySelector('[data-image-groups]');
const layout = document.querySelector('[data-image-layout]');
const waiting = document.querySelector('[data-image-waiting]');
const paste = window.pasteImageWords;
let list = document.querySelector('[data-images]');
const motion = createCardMotion(() => list);
let refreshRequest = 0;
const pendingAnswers = () => [...pictureStates.values()].filter(state => state.answer);
const refreshSeconds = () => list.dataset.refreshSeconds;
const imageLink = () => new URLSearchParams(location.hash.slice(1));
const currentImageSnapshot = snapshotOrder();
// The server process that served the newest snapshot. A restart loses its record of finished sends.
let serverGeneration = pageRefreshFacts().generation;
function apply() {
  layout.hidden = list.dataset.waitingImages.split(' ').includes(imageLink().get('image'));
  waiting.hidden = !layout.hidden;
  empty.hidden = Boolean(list.querySelector('article:not([hidden],[data-send-held])'));
  showGroups();
  empty.textContent = 'No images registered.';
}
// One row for each run of shown images from the same owner; the row opens the first image of the run.
function showGroups() {
  const rows = [];
  list.querySelectorAll('article[data-owner]:not([hidden],[data-send-held])').forEach(card => {
    const last = rows[rows.length - 1];
    if (last && last.owner === card.dataset.owner) { last.count++; return; }
    rows.push({owner: card.dataset.owner, card, count: 1});
  });
  groups.replaceChildren(...rows.map(row => {
    const link = document.createElement('a');
    link.href = '#' + row.card.id;
    link.addEventListener('click', event => {
      event.preventDefault();
      selectImage(row.card);
    });
    const name = row.card.dataset.ownerName;
    [name, String(row.count), row.card.querySelector('time').textContent].forEach((text, index) => {
      const cell = document.createElement('span');
      if (index === 0) {
        const label = row.card.querySelector('.image-details dd .staff-name');
        if (label) cell.append(label.cloneNode(true)); else cell.textContent = text;
      } else cell.textContent = text;
      if (index === 1) cell.className = 'group-count';
      link.append(cell);
    });
    return link;
  }));
  groups.hidden = rows.length === 0;
}
const draftStorageKey = 'images.answer-drafts:' + location.pathname;
const unconfirmedSend = """ + json.dumps(send_hold.MAY_HAVE_LEFT) + r""";
const pictureStates = new Map();
const forms = root => [...root.querySelectorAll('form[data-image-form]')];
const imageId = form => form.elements.image.value;
const attemptKey = form => form.elements.retry_key?.value;
const formStatus = form => form.querySelector('[data-image-status]');
function pictureState(image) {
  if (!pictureStates.has(image)) {
    pictureStates.set(image, {draft: null, revision: 0, active: null, draftError: '', attempts: new Map()});
  }
  return pictureStates.get(image);
}
try {
  for (const [image, {words, token, round, retryAction, retryRound, title, unavailable, error}] of
       JSON.parse(sessionStorage.getItem(draftStorageKey) || '[]')) {
    const state = pictureState(image);
    state.draft = {words, token, round, retryAction, retryRound, title, unavailable};
    state.draftError = error || '';
  }
} catch { /* The browser may block storage. */ }
function preventDraftLoss(event) {
  event.preventDefault();
  event.returnValue = true;
}
function saveDrafts() {
  const drafts = [];
  for (const [image, {draft, draftError}] of pictureStates) {
    if (draft && (draft.words || draft.retryAction || draftError)) drafts.push([image, {...draft, error: draftError}]);
  }
  try {
    if (drafts.length) sessionStorage.setItem(draftStorageKey, JSON.stringify(drafts));
    else sessionStorage.removeItem(draftStorageKey);
    removeEventListener('beforeunload', preventDraftLoss);
    return true;
  } catch {
    if (drafts.some(([, draft]) => draft.words)) {
      addEventListener('beforeunload', preventDraftLoss);
      return false;
    }
    removeEventListener('beforeunload', preventDraftLoss);
    return true;
  }
}
function readEdit(form, state, edited = false) {
  const {feedback, token, feedback_round: round} = form.elements;
  const words = paste.read(feedback);
  const changed = words !== (state.draft?.words ?? '');
  if (edited || changed) state.revision++;
  const title = form.closest('article').querySelector('h2')?.textContent;
  state.draft = {...(changed ? null : state.draft), words, token: token.value, round: round.value, title};
}
function showDraftNotices() {
  const previous = new Map([...draftNotices.children].map(notice => [notice.dataset.imageDraftNotice, notice]));
  for (const [image, state] of pictureStates) {
    const draft = state.draft;
    if (state.answer || !draft?.unavailable || (!draft.words && !state.draftError)) continue;
    let notice = previous.get(image);
    if (!notice) {
      notice = document.createElement('div');
      notice.dataset.imageDraftNotice = image;
      const status = document.createElement('p');
      status.setAttribute('role', 'status');
      const words = document.createElement('textarea');
      words.dataset.pasteImage = '';
      words.readOnly = true;
      words.rows = 3;
      const dismiss = document.createElement('button');
      dismiss.type = 'button';
      dismiss.textContent = 'Discard draft';
      dismiss.onclick = () => {
        clearDraft(state);
        showDraftNotices();
      };
      notice.append(status, words, dismiss);
      draftNotices.append(notice);
    }
    previous.delete(image);
    const [status, words] = notice.children;
    const title = draft.title || 'Picture ' + image;
    const text = title + '. ' + (state.draftError || 'The picture is no longer open. Your draft was kept.');
    if (status.textContent !== text) status.textContent = text;
    words.setAttribute('aria-label', 'Draft for ' + title);
    if (paste.read(words) !== draft.words) paste.write(words, draft.words);
    words.hidden = !draft.words;
  }
  for (const notice of previous.values()) notice.remove();
  draftNotices.hidden = !draftNotices.children.length;
}
function matchesDraft(proofs, draft) {
  return proofs?.some(([action, round, words]) =>
    draft.retryAction === action && (draft.retryRound ?? null) === round && draft.words.trim() === words);
}
function restoreForms(root) {
  const editable = new Map(), attempts = new Set();
  const closed = new Set((root.dataset.closedDrafts || '').split(' '));
  const registration = root.dataset.registeredImageTokens;
  const registered = registration === undefined ? null : new Set(registration.split(' '));
  const confirmed = JSON.parse(root.dataset.confirmedDrafts || '{}');
  const saved = JSON.parse(root.dataset.savedDrafts || '{}');
  for (const form of forms(root)) {
    const image = imageId(form), key = attemptKey(form), state = pictureState(image);
    if (state.answer) {
      form.closest('article').remove();
      continue;
    }
    if (key) {
      attempts.add(key);
      const error = state.attempts.get(key) || '';
      state.attempts.set(key, error);
      if (error) showActionFailure(formStatus(form), error);
    } else {
      editable.set(image, form);
    }
  }
  for (const [image, state] of pictureStates) {
    if (state.answer) continue;
    const form = editable.get(image);
    if (state.draft) {
      const {token} = state.draft;
      if (((form || closed.has(token)) && matchesDraft(confirmed[token], state.draft)) ||
        (!form && !state.draftError && matchesDraft(saved[token], state.draft))) {
        state.draft = null;
        state.draftError = '';
      } else if (form) {
        delete state.draft.unavailable;
      } else if (closed.has(token) || (registered && !registered.has(token)) || state.draftError) {
        state.draft.unavailable = true;
      }
    }
    for (const [key, error] of state.attempts) {
      // A missing card does not confirm delivery.
      if (!attempts.has(key) && !error) state.attempts.delete(key);
    }
    const draft = state.draft;
    if (form) {
      if (draft) paste.write(form.elements.feedback, draft.words);
      showActionFailure(formStatus(form), state.draftError);
    } else if (!draft && !state.attempts.size) {
      pictureStates.delete(image);
    }
  }
  saveDrafts();
  showDraftNotices();
}
function setPictureSubmitting(image, submitting) {
  for (const form of forms(list)) {
    if (imageId(form) === image) setCardSubmitting(form, submitting);
  }
}
function clearDraft(state, form) {
  state.draft = null;
  state.draftError = '';
  if (form) paste.write(form.elements.feedback, '');
  saveDrafts();
}
function syncAnswerRoutes(form, draft) {
  const [current, ...saved] = form.querySelectorAll('[data-image-answer-route]');
  if (!current) return;
  const words = paste.read(form.elements.feedback).trim();
  for (const button of form.querySelectorAll('button[value="feedback"],button[value="approved"]')) {
    const round = (draft?.retryAction === button.value ? draft.retryRound : undefined)
      ?? form.elements.feedback_round.value;
    const route = saved.find(({dataset}) => dataset.answerAction === button.value &&
      dataset.answerRound === round && dataset.answerWords === words) ?? current;
    button.dataset.imageAnswerProducer = route.dataset.imageAnswerRoute;
    button.dataset.imageAnswerRecipients = route.dataset.imageAnswerRecipients;
    const receiver = sendReceiver(route);
    if (receiver === undefined) button.removeAttribute('data-send-receiver');
    else button.dataset.sendReceiver = receiver ?? '';
    updateSendLabel(button);
  }
}
// A refresh replaces every card, so each sequence keeps its shown image here by its card id.
const sequencePlaces = new Map();
const macKeys = /Mac/.test(navigator.userAgentData?.platform || navigator.platform);
function showSequence(box, index) {
  const images = [...box.querySelectorAll('[data-sequence-image]')];
  const place = Math.min(images.length - 1, Math.max(0, index));
  sequencePlaces.set(box.id, place);
  images.forEach((image, position) => { image.hidden = position !== place; });
  box.querySelector('[data-sequence-index]').textContent = String(place + 1);
  box.querySelector('[data-sequence-name]').textContent = images[place].dataset.sequenceLabel;
  for (const button of box.querySelectorAll('[data-sequence-show]')) {
    button.setAttribute('aria-current', String(Number(button.dataset.sequenceShow) === place));
  }
  for (const button of box.querySelectorAll('[data-sequence-move]')) {
    const next = place + Number(button.dataset.sequenceMove);
    button.disabled = next < 0 || next >= images.length;
  }
}
function showSequences(root) {
  for (const box of root.querySelectorAll('[data-image-sequence]')) {
    if (macKeys) box.querySelectorAll('[data-sequence-key]').forEach(key => {
      key.textContent = key.dataset.sequenceKey === '-1' ? '◀' : '▶';
    });
    showSequence(box, sequencePlaces.get(box.id) ?? 0);
  }
}
// A button that turns off at the end of the sequence hands focus to the sequence, so the keys keep working.
document.addEventListener('click', event => {
  const control = event.target instanceof Element ? event.target.closest('[data-sequence-move],[data-sequence-show]') : null;
  const box = control?.closest('[data-image-sequence]');
  if (!box) return;
  const place = 'sequenceShow' in control.dataset ? Number(control.dataset.sequenceShow)
    : (sequencePlaces.get(box.id) ?? 0) + Number(control.dataset.sequenceMove);
  showSequence(box, place);
  if (control.disabled) box.focus({preventScroll: true});
});
document.addEventListener('keydown', event => {
  const box = event.target instanceof Element ? event.target.closest('[data-image-sequence]') : null;
  const step = {ArrowLeft: -1, ArrowRight: 1}[event.key];
  if (!box || !step || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  event.preventDefault();
  showSequence(box, (sequencePlaces.get(box.id) ?? 0) + step);
});
// The zoom moves through the whole sequence. When it closes, the card shows the last image that the zoom showed.
document.addEventListener('close', event => {
  if (!(event.target instanceof Element) || !event.target.matches('[data-image-zoom-dialog]')) return;
  const box = document.activeElement?.closest('[data-image-sequence]');
  const label = event.target.querySelector('[data-image-zoom-badge]')?.textContent;
  const shown = box && [...box.querySelectorAll('[data-sequence-image]')]
    .find(link => link.dataset.imageZoomLabel === label);
  if (!shown) return;
  showSequence(box, Number(shown.dataset.sequenceImage));
  shown.focus({preventScroll: true});
}, true);
function bind(root) {
  showSequences(root);
  for (const form of forms(root)) {
    const state = pictureState(imageId(form));
    syncAnswerRoutes(form, state.draft);
    form.elements.feedback?.addEventListener('input', () => {
      readEdit(form, state, true);
      syncAnswerRoutes(form, state.draft);
      saveDrafts();
    });
    form.addEventListener('submit', submit);
  }
}
async function submit(event) {
  event.preventDefault();
  const form = event.currentTarget, image = imageId(form), state = pictureState(image);
  if (state.active || cardSubmitBlocked(form)) return;
  const action = event.submitter?.value, key = attemptKey(form), question = action === 'question';
  if (!key) readEdit(form, state);
  const status = formStatus(form), draft = state.draft;
  if ((question || action === 'feedback') && !draft.words.trim()) {
    state.draftError = question ? 'Enter a question first.' : 'Enter feedback first.';
    showActionFailure(status, state.draftError);
    return;
  }
  const {retryAction, retryRound} = draft ?? {};
  syncAnswerRoutes(form, draft);
  const body = new URLSearchParams(new FormData(form, event.submitter));
  const producer = event.submitter?.dataset.imageAnswerProducer;
  if (producer) body.set('producer', producer);
  const recipients = event.submitter?.dataset.imageAnswerRecipients;
  if (recipients) {
    body.set('recipients', recipients);
    body.set('receiver', sendReceiver(event.submitter) ?? '');
  }
  if (!key) {
    if (!question) {
      if (draft.retryAction === action && draft.retryRound !== undefined) body.set('feedback_round', draft.retryRound);
      draft.retryAction = action;
      draft.retryRound = body.get('feedback_round') ?? undefined;
    }
    state.draftError = '';
  }
  const request = {revision: state.revision, key};
  state.active = request;
  ++refreshRequest;
  setPictureSubmitting(image, true);
  const field = form.elements.feedback;
  if (field) field.readOnly = true;
  if (!key) showActionFailure(status);
  saveDrafts();
  const card = form.closest('article');
  const hold = holdCard(card, hidden => { if (hidden) apply(); });
  let postFailed = false, retryable = true, checkingSend = true;
  let answerId;
  try {
    const response = await hold.post(location.pathname, {
      method: 'POST', body, requestTimeoutSeconds: pageRequestSeconds(),
      onRequestId: id => { if (!question) answerId = id; },
    }, sendReceiver(event.submitter));
    checkingSend = false;
    if (!response.ok) {
      retryable = response.status >= 500;
      const reason = await response.json().then(body => body.reason, () => '');
      checkingSend = reason === unconfirmedSend || response.headers.get('X-Send-Hold-Outcome') === 'missing';
      throw new Error(reason || 'HTTP ' + response.status);
    }
    if (field && paste.read(field) !== (state.draft?.words ?? '')) {
      readEdit(form, state);
      saveDrafts();
    }
    if (!key && state.active === request && state.revision === request.revision) {
      clearDraft(state, form);
    }
    if (question) {
      card.remove();
      list.dataset.waitingImages += ' ' + card.dataset.image;
      apply();
    } else {
      if (request.key) state.attempts.delete(request.key);
      const savedAnswer = form.closest('[data-saved-image-answer]');
      if (savedAnswer && card.querySelectorAll('[data-saved-image-answer]').length > 1) {
        hold.restore();
        savedAnswer.remove();
        apply();
      } else if (hold.restore()) {
        card.remove();
        apply();
      } else await motion.removeCard(card, apply);
    }
  } catch (error) {
    postFailed = true;
    const undone = error instanceof SendUndone;
    if (undone) checkingSend = false;
    if (checkingSend) {
      state.answer = answerId;
      state.answerGeneration = serverGeneration;
      hold.hide();
    } else hold.restore();
    const message = undone ? error.message : saveTimeoutWords(error) || 'Not sent: ' + error.message;
    if (request.key) state.attempts.set(request.key, message);
    else {
      state.draftError = message;
      if (!checkingSend && (!retryable || undone) && !question && state.revision === request.revision) {
        state.draft.retryAction = undone ? retryAction : undefined;
        state.draft.retryRound = undone ? retryRound : undefined;
      }
      saveDrafts();
    }
    showActionFailure(status, message);
    apply();
    if (undone) field?.focus();
  } finally {
    state.active = null;
    if (!checkingSend) {
      setPictureSubmitting(image, false);
      if (field) field.readOnly = false;
    }
    pageRefresh.changed();
    if (question && !postFailed) void pageRefresh.refresh(true);
    else void pageRefresh.refresh(true, error => {
      if (!postFailed || checkingSend) showActionFailure(actionFailure, 'Update failed: ' + error.message);
    });
  }
}
const sending = () => [...pictureStates.values()].some(state => state.active);
async function refresh(_supersede=false,current=()=>true,pauseForTyping=()=>{}) {
  const own = ++refreshRequest;
  const isCurrent = () => own === refreshRequest && current();
  try {
    const query = new URLSearchParams();
    for (const state of pendingAnswers()) query.append('after-answer', state.answer + '@' + state.answerGeneration);
    for (const [image, state] of pictureStates) {
      if (state.draft?.retryAction) {
        query.append('draft', image + '.' + state.draft.token);
      }
    }
    const url = location.pathname + (query.size ? '?' + query : '');
    const response = await fetch(url, {cache: 'no-store', signal: pageRequestSignal()});
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const markup = await response.text();
    const pause = pauseForTyping();
    if (pause) await pause;
    if (!isCurrent()) return;
    const page = new DOMParser().parseFromString(markup, 'text/html');
    const fresh = page.querySelector('[data-images]');
    const previous = forms(list);
    if (!sending()) {
      for (const form of previous) {
        if (form.elements.feedback) readEdit(form, pictureState(imageId(form)));
      }
    }
    const newer = reloadForNewScript(page, () => sending() || !saveDrafts());
    if (newer) return newer;
    const facts = pageRefreshFacts(page);
    if (!currentImageSnapshot(facts)) return;
    if (sending()) return {busy: ''};
    serverGeneration = facts.generation;
    saveDrafts();
    if (!fresh) throw new Error('The page has no image list.');
    const previousRate = refreshSeconds();
    const handled = new Set(fresh.dataset.handledAnswers?.split(' '));
    for (const state of pendingAnswers()) {
      if (handled.has(state.answer)) {
        delete state.answer;
        delete state.answerGeneration;
      }
    }
    showActionFailure(actionFailure);
    restoreForms(fresh);
    const top = scrollY;
    const wasWaiting = !waiting.hidden;
    const restoreFocus = restoreFocusAfterRefresh();
    motion.finish();
    list.replaceWith(fresh);
    list = fresh;
    bind(list);
    apply();
    restoreFocus();
    if (previousRate !== refreshSeconds()) pageRefresh.restart();
    scrollTo({top, behavior: 'instant'});
    if (wasWaiting && waiting.hidden) scrollToLinkedImage();
    return facts;
  } catch (error) {
    if (isCurrent() && !sending()) throw error;
  }
}
function selectImage(target) {
  void motion.scrollCard(target);
}
function scrollToLinkedImage(animate = false) {
  const start = imageLink();
  const target = document.getElementById('image-' + start.get('image'));
  if (target && animate) selectImage(target);
  else if (target) motion.scroll(target, true);
}
addEventListener('hashchange', () => {
  apply();
  scrollToLinkedImage(true);
});
const pageRefresh = createPageRefresh(refresh, refreshSeconds);
document.addEventListener('click', event => {
  if (event.target.matches('[data-retry-image-read]')) void pageRefresh.refresh(true);
});
restoreForms(list);
bind(list);
// An image link opens its image at once.
apply();
scrollToLinkedImage();
})();"""
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, STYLE, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Register an image for the console's Mockups page, or delete one.")
    actions = parser.add_subparsers(dest="action", required=True)
    add = actions.add_parser("register", help="copy an image, a before and after pair, or a sequence to the Mockups page")
    _ = add.add_argument("--image", type=Path, action="append", default=[],
                         help="the image file to copy; repeat it with --name for a sequence")
    _ = add.add_argument("--name", action="append", default=[], help="the name of each sequence image, in --image order")
    _ = add.add_argument("--two-halves", action="store_true", help="the image shows two halves in one file")
    _ = add.add_argument("--before", type=Path, help="the before image of a pair; give --after with it")
    _ = add.add_argument("--after", type=Path, help="the after image of a pair; give --before with it")
    _ = add.add_argument("--title", required=True, help="a short title on one line")
    _ = add.add_argument("--look-for", action="append", default=[], help="one point to check; repeat for each point")
    _ = add.add_argument("--owner", required=True, help="the staff id that owns the image")
    subject = add.add_mutually_exclusive_group(required=True)
    _ = subject.add_argument("--change", help="the change id, such as sdlc/C12")
    _ = subject.add_argument("--phase", help="the phase id")
    _ = add.add_argument("--list-item", help="the item in morty's List, such as L324")
    remove = actions.add_parser("delete", help="remove an image and its folder")
    _ = remove.add_argument("--id", required=True, help="the image id")
    reply = actions.add_parser('answer', help='answer a question and return the image to the user')
    _ = reply.add_argument('--id', required=True, help='the image id')
    _ = reply.add_argument('--question', required=True, help='the question id, such as Q1')
    _ = reply.add_argument('--text', required=True, help='the answer for the user')
    _ = reply.add_argument(new_item_answer.NEW_ITEM_OPTION, default='', help=new_item_answer.NEW_ITEM_HELP)
    args = parser.parse_args(arguments)
    try:
        if cast(str, args.action) == "register":
            change, phase = cast(str | None, args.change), cast(str | None, args.phase)
            images, names = cast(list[Path], args.image), cast(list[str], args.name)
            before, after = cast(Path | None, args.before), cast(Path | None, args.after)
            sequence: tuple[tuple[Path, str], ...] = ()
            if len(images) == 1 and not names and before is None and after is None:
                shown = images[0]
            elif len(images) > 1 and len(names) == len(images) and before is None and after is None:
                shown, sequence = images[0], tuple(zip(images, names, strict=True))
            elif not images and not names and before is not None and after is not None:
                shown = after
            else:
                parser.error("give --image, two or more --image with one --name each, or --before and --after")
            record = register(shown, cast(str, args.title), staff.StaffId(cast(str, args.owner)),
                              f"Change {change}" if change is not None else f"Phase {phase}",
                              look_for=tuple(cast(list[str], args.look_for)), before=before,
                              list_item=cast(str | None, args.list_item), two_halves=cast(bool, args.two_halves),
                              sequence=sequence)
            replaced = replace_older_copies(review_link.review_root().resolve(), record)
            origin = f"http://{review_link.link_host()}:{conf.read('review_links').whole('server_port')}"
            print(f"registered {record['id']}: "
                  + " ".join(f"{origin}{image_path(record, file)}" for _, file in shown_files(record)))
            place = console.place_query("images", f"{PAGE_PATH}#image={record['id']}")
            print(f"Image link: {origin}/{change_page.CONSOLE_FOLDER}/{place}")
            for older in replaced:
                print(f"replaced {older}: the same owner, List item and title")
        elif cast(str, args.action) == 'answer':
            answer_question(review_link.review_root().resolve(), cast(str, args.id), cast(str, args.question),
                            new_item_answer.checked_text(cast(str, args.text), cast(str, args.new_item)))
            print(f"answered {cast(str, args.id)} {cast(str, args.question)}")
        else:
            delete(review_link.review_root().resolve(), cast(str, args.id))
            print(f"deleted {cast(str, args.id)}")
    except (*review_link.SNAPSHOT_ERRORS, staff.StaffRefused) as error:
        print(f"images: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
