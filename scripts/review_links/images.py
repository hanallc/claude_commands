"""Store console images and temporary change images in separate folders."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import Enum
from functools import cached_property, lru_cache
from importlib import import_module
from pathlib import Path
from time import monotonic
from types import MappingProxyType
from typing import Literal, cast, overload, override
from urllib.parse import parse_qs

from scripts.list_stop.admission import admitted
from scripts.agents.remote import local_machine
from scripts.production import change_review, list_records
from scripts.production.list_records import ImageAnswerChange, ListItem
from scripts.console_text import check as console_text
from scripts.notify.review import CaptionLayout, ConsoleDraft

from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import shown_time
from scripts.message import send_result
from scripts.message.address import STAFF_PREFIX
from scripts.production.delivery_state import QuestionSendState
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production import new_item_answer, record_store, staff, the_list
from scripts.review_links import list_question_delivery, pasted_image, picture_links, staff_names
from scripts.review_links import question_record
from scripts.review_links.image_store import AnswerDraft as _AnswerDraft, feedback_round as feedback_round
from scripts.review_links.image_store import images_root as images_root, records as records
from scripts.review_links import change_browser, change_page, console, image_store, page_frame, page_question, page_version
from scripts.review_links import review_link, review_submissions

PAGE_NAME = picture_links.PAGE_NAME
PAGE_PATH = picture_links.PAGE_PATH
LOCK = image_store.LOCK
SENDER = Path(__file__).stem
MOCKUPS_RECOVERY_INITIAL_SECONDS = 5.0
MOCKUPS_RECOVERY_MAX_SECONDS = 300.0
# Each answer button and the first line of the message that it sends to the owner.
# Feedback always means the image is not approved.
ANSWERS = image_store.ANSWERS
# A page loaded before the answer buttons existed can still post delete.
ACTIONS = frozenset(("delete", "question", "retry", "check", *ANSWERS))
ANSWER_PREFIX = image_store.ANSWER_PREFIX
ANSWER_PENDING = "Send has not confirmed acceptance yet."
NEW_PICTURE_REQUEST = "Show the user a new picture unless the feedback asks you to skip it."


def mockups_owner() -> staff.StaffId:
    """Read the Mockups page owner: the recipient when no other recipient of an answer is available."""
    return staff.StaffId(conf.read("console").values("page.images.owner").get("page.images.owner", ""))


NO_OPEN_QUESTIONS: Mapping[str, QuestionSendState] = MappingProxyType({})


@dataclass(frozen=True)
class ImageReview:
    record: image_store.ImageRecord
    open_questions: Mapping[str, QuestionSendState] = NO_OPEN_QUESTIONS

    def visible(self) -> bool:
        if "feedback_at" in self.record:
            return False
        if self.open_questions:
            return any(not delivery.waits for delivery in self.open_questions.values())
        return True


class AnswerNotSent(Exception):
    """The server could not save or send the answer."""


class SavedAnswerAwaitingDelivery(AnswerNotSent):
    """The server has the words and will send them again."""


@dataclass(frozen=True)
class ImageAnswerSent:
    draft_confirmed: bool = False
    keep_picture: bool = False
    pending: bool = False
    waits: tuple[tuple[staff.StaffId, send_result.HandoffWait], ...] = ()
    accepted: tuple[staff.StaffId, ...] = ()


@dataclass(frozen=True)
class SavedImageAnswer:
    directory: Path
    identity: str
    key: str
    keep_picture: bool
    claim: file_lock.ExclusiveLock | None

    def release(self) -> None:
        if self.claim is not None:
            self.claim.release()


class ImageRecipientReading(Enum):
    CURRENT = "resolve the recipients for an older form"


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


def list_link_picture(root: Path, identity: str) -> image_store.ImageRecord | image_store.PictureUnavailable:
    """Read the picture a List link opens if it still belongs in the Links box."""
    directory = images_root(root)
    destination = image_store.page_picture_link_destination(directory, identity)
    if isinstance(destination, image_store.PictureUnavailable):
        return destination
    folder = directory / destination.identity
    # Read the folder so the Studio cache detects a change to the marker.
    with os.scandir(folder) as entries:
        if any(entry.name == image_store.REMOVED for entry in entries):
            return image_store.PictureUnavailable.DELETED
    return image_store.read_record(folder)


def question_delivery(status: change_page.DeliveryStatus, saved: change_page.SavedQuestionDelivery
                      ) -> QuestionSendState:
    """Read the delivery state while the caller holds the delivery lock."""
    delivery = change_page.question_delivery_view(status, saved)
    if delivery.state in (QuestionSendState.READY, QuestionSendState.PREPARED) and status.startup_recovery_pending.is_set():
        return QuestionSendState.SENDING
    return delivery.state


def _picture_questions(record: image_store.ImageRecord, item: ImageListEntry) -> tuple[question_record.Question, ...]:
    if not isinstance(item, ListItem):
        return ()
    return list_question_delivery.work_questions(item, f"image/{record['id']}")


def _with_questions(record: image_store.ImageRecord, questions: tuple[question_record.Question, ...]
                    ) -> image_store.ImageRecord:
    if not questions:
        return record
    # TEMPORARY: removed in List 2973 phase 4
    return {**record, "questions": [*record.get("questions", []),
                                    *(question_record.stored(question) for question in questions)]}


def question_picture_lines(source_key: str, question_id: str) -> tuple[str, ...]:
    """Give the lines of the pictures that arrived after the words of a filed Mockups question."""
    kind, _, identity = source_key.partition("/")
    if kind != "image":
        return ()
    try:
        record = image_store.read_record(images_root(review_link.review_root().resolve()) / identity)
    except (OSError, ValueError, KeyError, TypeError):
        # A deleted picture record has no lines.
        return ()
    return tuple(record.get("question_pictures", {}).get(question_id, {}).values())


def image_review(status: change_page.DeliveryStatus, record: image_store.ImageRecord,
                 listings: ImageListRecords | None = None) -> ImageReview:
    item = ((listings or ImageListRecords()).read(record, record["list_item"])
            if "list_item" in record else ImageListReading.UNLINKED)
    questions = _picture_questions(record, item)
    pending: dict[str, change_page.SavedQuestionDelivery] = {}
    if isinstance(item, ListItem):
        keeper = linked_image_keeper(record, item.id)
        for question in questions:
            if question.answer is None:
                target = list_question_delivery.list_question_target(keeper, item, question.recipient_id(keeper))
                pending[question.question_id] = target.saved(question)
    # TEMPORARY: removed in List 2973 phase 4
    for saved in record.get("questions", []):
        if saved["answer"] is None:
            target = change_page.image_question_target(images_root(status.root) / record["id"] / image_store.RECORD, record)
            _ = pending.setdefault(saved["question_id"], target.saved(question_record.read(saved)))
    shown: image_store.ImageRecord = _with_questions(record, questions)
    if pictures := record.get("question_pictures"):
        # The receipt matches the original words. Add the lines only to the question on the page.
        shown = {**shown, "questions": [
            {**row, "words": question_record.shown_words(row["words"], pictures.get(row["question_id"], {}).values())}
            for row in shown.get("questions", [])]}
    if not pending:
        return ImageReview(shown)
    with status.locked():
        return ImageReview(shown, {key: question_delivery(status, entry) for key, entry in pending.items()})


def waiting_images(request: console.NewsRequest, *, status: change_page.DeliveryStatus | None = None) -> frozenset[str]:
    """Name the images that wait for the user, for the console's new mark."""
    if status is None:
        status = change_page.DeliveryStatus(request.root)
    waiting: set[str] = set()
    listings = ImageListRecords()
    for record in records(request.root):
        view = image_review(status, record, listings)
        if view.visible():
            # TEMPORARY: removed in List 2973 phase 4
            answers = [saved['question_id'] for saved in view.record.get('questions', []) if saved['answer'] is not None]
            waiting.add(record['id'] + (':'+answers[-1] if answers else ''))
    return frozenset(waiting)


@dataclass(frozen=True)
class ImageCaption:
    title: str
    look_for: tuple[str, ...]

    @property
    def text(self) -> str:
        return "\n".join((self.title, *(f"Look for: {line}" for line in self.look_for)))


def _title_limit_finding(title: str, limit: int) -> str:
    if len(title) <= limit:
        return ""
    return f"--title has {len(title)} characters. The limit is {limit}. Put the details in --look-for lines."


def _caption_fields(title: str, look_for: tuple[str, ...]) -> ImageCaption:
    title = title.strip()
    if title.splitlines() != [title]:
        raise ValueError("The image title must be one nonempty line.")
    lines = tuple(line.strip() for line in look_for)
    if any(line.splitlines() != [line] for line in lines):
        raise ValueError("Each --look-for value must be one nonempty line.")
    return ImageCaption(title, lines)


def _prepare_caption_rewrite(draft: ConsoleDraft, limit: int, extra: str) -> ConsoleDraft:
    if not draft.text.endswith(extra):
        raise ValueError("Keep the picture names and review answers.")
    title, *lines = draft.text.removesuffix(extra).splitlines()
    if any(not line.startswith("Look for:") for line in lines):
        raise ValueError("The caption needs a title and Look for lines.")
    caption = _caption_fields(title, tuple(line.removeprefix("Look for:") for line in lines))
    if finding := _title_limit_finding(caption.title, limit):
        raise ValueError(finding)
    return ConsoleDraft(caption.text + extra)


def register(image: Path, title: str, owner: staff.StaffId, subject: str,
             *, look_for: tuple[str, ...] = (), before: Path | None = None,
             list_item: str | None = None, two_halves: bool = False,
             sequence: tuple[tuple[Path, str], ...] = (),
             review_brief: image_store.ImageReviewBrief | None = None) -> image_store.ImageRecord:
    """Register one image, a before and after pair, or a named sequence for its staff owner.

    A sequence names every image in order, and image is its first image.
    """
    limit = conf.read("review_links").whole("max_chars.image_title")
    caption = _caption_fields(title, look_for)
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
    directory = images_root(review_link.review_root().resolve())
    files = (image, *(path for path, _ in sequence), *((before,) if before is not None else ()))
    if two_halves and image.suffix.casefold() in image_store.VIDEO_SUFFIXES:
        raise ValueError(image_store.VIDEO_RULE)
    key = console_text.draft_key("image-caption", str(directory), owner, list_item or "", layout,
                                 *(str(path.resolve()) for path in files))
    lines = [f"Name: {name}" for name in names]
    if review_brief:
        for field in ("purpose", "changes", "decision"):
            if answer := review_brief.get(field, "").strip():
                lines.append(f"{field.capitalize()}: {answer}")
    extra = "".join(f"\n{line}" for line in lines)
    console_text.require(caption.text + extra, "image caption", identity=key, caption_layout=layout, list_item=list_item,
                         caller_findings=_title_limit_finding(caption.title, limit),
                         prepare_rewrite=lambda draft: _prepare_caption_rewrite(draft, limit, extra))
    with record_store.list_destination_lock() if list_item is not None else nullcontext():
        keeper = the_list.image_list_keeper(list_item) if list_item is not None else None
        record = image_store.register_file(image, directory, caption.title, str(owner), subject, look_for=caption.look_for, before=before,
                                           list_item=list_item, list_keeper=keeper, sequence=sequence,
                                           allow_video=True, review_brief=review_brief)
    console_text.clear_refusal(key)
    return record


def delete(root: Path, identity: str) -> None:
    """Remove the card from Mockups and keep the picture files."""
    if not image_store.IDENTITY.fullmatch(identity):
        raise ValueError(f"{identity}: not an image id")
    directory = images_root(root)
    if not directory.is_dir():
        raise ValueError(f"no image {identity}")
    folder = directory / identity
    with file_lock.exclusive(directory / LOCK):
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"no image {identity}")
        try:
            if image_store.is_removed(folder):
                raise FileExistsError(identity)
            record = image_store.read_record(folder)
            try:
                _ = image_store.read_answers(directory, identity)
            except FileNotFoundError:
                image_store.write_answers(directory, image_store.new_answers(record))
            (folder / image_store.REMOVED).touch(exist_ok=False)
        except (FileExistsError, FileNotFoundError) as error:
            raise ValueError(f"no image {identity}") from error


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
            # TEMPORARY: removed in List 2973 phase 4
            if (older["id"] == record["id"] or older["owner"] != record["owner"]
                    or older.get("list_item") != record.get("list_item") or older["title"] != record["title"]
                    or "feedback_at" in older or older.get("questions")):
                continue
            if "list_item" in older:
                item = ImageListRecords().read(older, older["list_item"])
                if item is ImageListReading.UNAVAILABLE or _picture_questions(older, item):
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


def _clean_links(root: Path, *, write: bool) -> the_list.PictureLinkCleanup:
    directory = images_root(root)
    missing_folder = f"Mockups images folder is missing or is not a directory at {directory}."
    try:
        original = directory.stat()
    except (FileNotFoundError, NotADirectoryError) as error:
        raise ValueError(missing_folder) from error
    if not stat.S_ISDIR(original.st_mode):
        raise ValueError(missing_folder)
    folder_identity = (original.st_dev, original.st_ino)
    needles = (picture_links.PAGE_LINK.encode(), picture_links.CONSOLE_LINK.encode())
    linked_ids: set[str] = set()
    failed_reads: dict[str, str] = {}

    def candidate(text: bytes) -> bool:
        return any(needle in text for needle in needles)

    def collect(text: str) -> picture_links.RewrittenPictureLinks:
        linked_ids.update(picture_links.picture_ids(text))
        return picture_links.RewrittenPictureLinks(text, ())

    def rewrite(text: str) -> picture_links.RewrittenPictureLinks:
        result = picture_links.rewrite(text, directory=directory)
        if result.deleted_pictures:
            changed_folder = f"The Mockups images folder changed during cleanup at {directory}."
            try:
                current = directory.stat()
            except OSError as error:
                raise OSError(changed_folder) from error
            if (current.st_dev, current.st_ino) != folder_identity:
                raise OSError(changed_folder)
        return result

    def report_unreadable(text: str) -> picture_links.RewrittenPictureLinks:
        for identity in picture_links.picture_ids(text):
            if (reason := failed_reads.get(identity)) is not None:
                raise OSError(reason)
        return picture_links.RewrittenPictureLinks(text, ())

    scan = the_list.clean_picture_links(candidate, collect, write=False)
    if not linked_ids:
        return scan
    for identity in sorted(linked_ids):
        try:
            destination = image_store.picture_link_destination(directory, identity)
        except OSError as error:
            failed_reads[identity] = str(error)
        else:
            if isinstance(destination, image_store.LivePicture):
                return the_list.clean_picture_links(candidate, rewrite, write=write)
    if failed_reads:
        report = the_list.clean_picture_links(candidate, report_unreadable, write=False)
        if report.failures:
            return report
    raise ValueError(f"No List picture link resolves to a live picture in {directory}. Check the Mockups images folder.")


def _count_word(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def console_token(root: Path) -> str:
    return change_browser.browser_manifest(change_page.console_folder(root))[0]


def request_token(token: str, identity: str) -> str:
    return hmac.new(token.encode(), ("image:" + identity).encode(), hashlib.sha256).hexdigest()


def _owner_reference_signature(token: str, identity: str, reference: str) -> str:
    return hmac.new(token.encode(), f"image-owner:{identity}:{reference}".encode(), hashlib.sha256).hexdigest()


def _owner_reference(token: str, record: image_store.ImageRecord) -> str:
    fields = image_store.image_reference(dict(record), record["id"])
    reference = json.dumps({**fields, "title": record["title"]}, separators=(",", ":"))
    return _owner_reference_signature(token, record["id"], reference) + "." + reference


def sign_form_again(fields: Mapping[str, str], local: str, owner: Callable[[], str]) -> dict[str, str]:
    """Sign a picture form of this machine for the owner machine. Give nothing for a wrong token."""
    identity = fields["image"]
    if not secrets.compare_digest(fields["token"].encode(), request_token(local, identity).encode()):
        return {}
    signed = {"token": request_token(owner(), identity)}
    signature, _, reference = fields.get("owner_reference", "").partition(".")
    if secrets.compare_digest(signature.encode(), _owner_reference_signature(local, identity, reference).encode()):
        signed["owner_reference"] = _owner_reference_signature(owner(), identity, reference) + "." + reference
    return signed


def _read_owner_reference(token: str, identity: str, signed: str) -> image_store.ImageAnswers:
    signature, _, reference = signed.partition(".")
    if not secrets.compare_digest(signature.encode(), _owner_reference_signature(token, identity, reference).encode()):
        raise question_record.AnswerRefused("the image owner reference does not match this page")
    fields = cast(object, json.loads(reference))
    if isinstance(fields, list):
        # Cards from before the List reference was signed contain three fields.
        owner, registered, title = cast(list[str], fields)
        fields = {"id": identity, "owner": owner, "registered_at": registered, "title": title}
    assert isinstance(fields, dict)
    saved = cast(dict[str, object], fields)
    title = saved["title"]
    assert isinstance(title, str)
    return {**image_store.image_reference(saved, identity),
            "heading": {"title": title, "look_for": []}, "attempts": {}}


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


def video_player(record: image_store.ImageRecord) -> str:
    path = html.escape(image_path(record), quote=True)
    identity = record["id"]
    return (f'<div class="video-slot"><div class="mockup-video"><video id="video-{identity}"'
            + f' src="{path}" playsinline preload="metadata"'
            + ' tabindex="0" role="button" aria-label="Enlarge video"></video>'
            + f'<div class="video-bar"><button id="video-play-{identity}" type="button" aria-label="Play">'
            + '<svg aria-hidden="true" width="16" height="16" viewBox="0 0 16 16" fill="currentColor">'
            + '<path d="M3 1L15 8L3 15Z"/><g><rect x="3" y="2" width="3.6" height="12" rx="1"/>'
            + '<rect x="9.4" y="2" width="3.6" height="12" rx="1"/></g></svg></button>'
            + f'<time>0:00</time><input id="video-time-{identity}" type="range" min="0" max="0" step="any" value="0" aria-label="Video time">'
            + '<time>0:00</time></div><p hidden>This browser cannot play the video.</p></div></div>')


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


def question_history_html(record: image_store.ImageRecord, open_questions: Mapping[str, QuestionSendState]) -> str:
    """Keep the newest question and failed sends above the fold."""
    # TEMPORARY: removed in List 2973 phase 4
    questions = sorted((question_record.read(saved) for saved in record.get('questions', [])),
                       key=lambda question: int(question.question_id[1:]))
    if not questions:
        return ""
    visible = [question_html(questions[-1], open_questions)]
    earlier: list[str] = []
    for question in questions[:-1]:
        markup = question_html(question, open_questions)
        if question.answer is None and open_questions.get(question.question_id) is QuestionSendState.FAILED:
            visible.append(markup)
        else:
            earlier.append(markup)
    if earlier:
        visible.append(page_frame.counted_fold_html(
            f'image-{record["id"]}-questions', 'Earlier questions', len(earlier), ''.join(earlier)))
    return ''.join(visible)


def _answer_form(identity: str, token: str, round_id: str, feedback_rows: int, *,
                 receiver: page_frame.SendReceiver = page_frame.SendWithoutName.UNAVAILABLE,
                 question_receiver: page_frame.SendReceiver = page_frame.SendWithoutName.UNAVAILABLE,
                 routes: str = "", question: bool = True, owner_reference: str = "", question_round: str = "") -> str:
    closing_buttons = ''.join(
        page_frame.send_button(label, receiver, f'type="submit" name="action" value="{action}"' + (' disabled' if action == "feedback" else ""))
        for action, label in (("approved", "Approved"), ("feedback", "Send Feedback")))
    returning_buttons = (page_frame.send_button("Ask question", question_receiver, 'type="submit" name="action" value="question" disabled')
                         if question else "")
    question_data = f' data-question-round="{question_round}"' if question_round and question_round != round_id else ""
    return (f'<form method="post" data-image-form{question_data} data-owner-reference="{html.escape(owner_reference, quote=True)}">'
            + f'<input type="hidden" name="image" value="{identity}">'
            + f'<input type="hidden" name="token" value="{token}">'
            + f'<input type="hidden" name="feedback_round" value="{round_id}">'
            + f'<label for="feedback-{identity}">Feedback</label>'
            + f'<textarea id="feedback-{identity}" name="feedback" rows="{feedback_rows}" autocomplete="off" '
            + f'{pasted_image.ATTRIBUTE}="feedback-{identity}"></textarea>' + page_frame.SAVE_WAIT
            + page_frame.review_action_groups(closing_buttons, returning_buttons)
            + routes + '<span role="status" data-image-status hidden></span></form>')


def _card_heading(record: image_store.ImageHeading, brief: str = "") -> str:
    title = html.escape(record["title"])
    lines = "".join(f"<li>{html.escape(line)}</li>" for line in record["look_for"])
    look_for = f'<ul class="image-look-for">{lines}</ul>' if lines else ""
    style = " image-title-with-brief" if brief else ""
    return f'<h2 class="image-title{style}">{title}</h2>{brief}{look_for}'


def _card_brief(record: image_store.ImageRecord, item: ImageListEntry) -> str:
    brief = record.get("review_brief", {})
    answers = "".join(
        f"<div><dt>{label}</dt><dd>{html.escape(answer)}</dd></div>"
        for label, answer in (("What is this for?", brief.get("purpose")),
                              ("What changes?", brief.get("changes")),
                              ("What do you decide?", brief.get("decision")))
        if answer
    )
    if not answers:
        return ""
    item_line = ""
    if "list_item" in record:
        title = f" · {html.escape(item.title)}" if isinstance(item, ListItem) else ""
        item_line = f'<p class="image-list-item">List {html.escape(record["list_item"][1:])}{title}</p>'
    return f'{item_line}<dl class="image-review-brief">{answers}</dl>'


def card(record: image_store.ImageRecord, token: str, members: staff.StaffSnapshot, feedback_rows: int,
         names: staff_names.StaffNames | staff_names.NameReading = staff_names.NameReading.CURRENT, *,
         open_questions: Mapping[str, QuestionSendState] = NO_OPEN_QUESTIONS, directory: Path | None = None,
         list_records: ImageListRecords | None = None, saved_attempts: str = "",
         linked_picture: bool = False, removed_attempts: str = "", editable: bool = True) -> str:
    """Render an image card. A link to a hidden card shows the picture and its details."""
    pair = "before" in record
    if Path(record["file"]).suffix.casefold() in image_store.VIDEO_SUFFIXES:
        pictures = video_player(record)
    elif "sequence" in record:
        pictures = sequence_pictures(record, record["sequence"])
    else:
        pictures = "".join(picture(record, label, file) for label, file in shown_files(record))
    added = datetime.fromisoformat(record["registered_at"])
    owner, name = owner_names(members, record["owner"])
    names = staff_names.for_page(names, members)
    member = members.by_id(staff.StaffId(record["owner"]))
    shown_owner = (names.html(record["owner"], name) + f" ({names.role_label(member.kind, member.kind)})"
                   if member is not None else html.escape(owner))
    show_answer_form = editable and not linked_picture
    item: ImageListEntry = ImageListReading.UNLINKED
    if "list_item" in record and (show_answer_form or record.get("review_brief")):
        item = (list_records or ImageListRecords()).read(record, record["list_item"])
    original_round = feedback_round(answered_question_ids(record))
    record = _with_questions(record, _picture_questions(record, item))
    actions = saved_attempts
    if show_answer_form:
        image_token = request_token(token, record["id"])
        answer_receiver, routes = image_answer_controls(record, members, directory, item)
        receiver = change_browser.receiver_names(members, (staff.StaffId(record["owner"]),))
        actions = _answer_form(
            record["id"], image_token, original_round, feedback_rows,
            question_round=feedback_round(answered_question_ids(record)),
            receiver=answer_receiver, question_receiver=receiver, routes=routes,
            owner_reference=_owner_reference(token, record)) + saved_attempts
    linked = ' data-linked-picture' if linked_picture else ''
    removed = f' data-removed-image="{record["id"]}"' if removed_attempts else ''
    details = ('<dl class="image-details">'
            + f'<dt>Owner:</dt><dd>{shown_owner}</dd>'
            + f'<dt>For  :</dt><dd>{html.escape(record["subject"])}</dd>'
            + f'<dt>Added:</dt><dd><time datetime="{html.escape(record["registered_at"], quote=True)}">'
            + f'{shown_time(added)}</time></dd></dl>'
            + (f'<div class="image-pair" data-image-zoom-group>{pictures}</div>' if pair else pictures)
            + question_history_html(record, open_questions))
    if removed_attempts:
        details = '<div data-linked-picture-details>' + details + '</div>'
    return (f'<article id="image-{record["id"]}"{' class="pair"' if pair else ''} data-image="{record["id"]}" '
            + f'data-owner="{html.escape(record["owner"], quote=True)}" data-owner-name="{html.escape(name, quote=True)}"'
            + f'{linked}{removed}>' + _card_heading(record, _card_brief(record, item))
            + details + actions + removed_attempts + '</article>')


def linked_image_keeper(record: image_store.ImageReference, identity: str) -> staff.StaffId:
    return staff.StaffId(record["list_keeper"]) if "list_keeper" in record else the_list.image_list_folder_keeper(identity)


class ImageListReading(Enum):
    UNLINKED = "the picture has no List link"
    UNAVAILABLE = "the linked List record is unreadable"


type ImageListEntry = ListItem | ImageListReading


class ImageListRecords:
    """Read each linked List record once during a page render."""

    def __init__(self) -> None:
        self.keepers: dict[str, staff.StaffId | Literal[ImageListReading.UNAVAILABLE]] = {}
        self.items: dict[tuple[staff.StaffId, str], ListItem | Literal[ImageListReading.UNAVAILABLE]] = {}

    def read(self, record: image_store.ImageReference, identity: str
             ) -> ListItem | Literal[ImageListReading.UNAVAILABLE]:
        if "list_keeper" in record:
            keeper = staff.StaffId(record["list_keeper"])
        else:
            if identity not in self.keepers:
                try:
                    self.keepers[identity] = the_list.image_list_folder_keeper(identity)
                except (list_records.ListError, OSError) as error:
                    print(f"review-links image {identity}: {error}", file=sys.stderr)
                    self.keepers[identity] = ImageListReading.UNAVAILABLE
            keeper = self.keepers[identity]
        if keeper is ImageListReading.UNAVAILABLE:
            return keeper
        key = (keeper, identity)
        if key not in self.items:
            try:
                self.items[key] = list_records.load(keeper, identity)
            except (list_records.ListError, OSError) as error:
                print(f"review-links image {identity}: {error}", file=sys.stderr)
                self.items[key] = ImageListReading.UNAVAILABLE
        return self.items[key]


def answer_recipients(owner: staff.StaffId, producer: staff.StaffId) -> tuple[staff.StaffId, ...]:
    return tuple(dict.fromkeys((owner, producer)))


def pending_answer_recipients(answer: image_store.AnswerDeliveryProgress, *,
                              expected: tuple[staff.StaffId, ...] = ()) -> tuple[staff.StaffId, ...]:
    """Return the recipients who still need the words."""
    return tuple(staff.StaffId(identity) for identity in (answer["recipients"] or expected)
                 if identity not in answer["confirmed"])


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


def image_answer_controls(record: image_store.ImageRecord, members: staff.StaffSnapshot,
                          directory: Path | None, item: ImageListEntry
                          ) -> tuple[page_frame.SendReceiver, str]:
    """Render the routes for new feedback and restored drafts."""
    owner = staff.StaffId(record["owner"])
    producer = item.producer if isinstance(item, ListItem) else owner
    if directory is None and item is ImageListReading.UNLINKED:
        return change_browser.receiver_names(members, (owner,)), ""

    def route(producer: staff.StaffId, recipients: tuple[staff.StaffId, ...], match: str = ""
              ) -> tuple[page_frame.SendReceiver, str]:
        receiver = ImageAnswerRoute.resolve(members, recipients).receiver
        control = page_frame.send_control("", receiver, show_receiver=True)
        return receiver, (f'<template data-image-answer-route="{html.escape(producer, quote=True)}"'
                          + control.attributes + match + _recipient_attributes(recipients) + '></template>')

    receiver, current = route(producer, answer_recipients(owner, producer))
    if directory is None:
        return receiver, current
    try:
        saved = image_store.read_page_answers(directory, record["id"])
        if saved["registered_at"]:
            _check_answer_registration(saved, record)
    except FileNotFoundError:
        return receiver, current
    except (ValueError, OSError) as error:
        print(f"review-links image {record['id']}: {error}", file=sys.stderr)
        return receiver, current
    routes = [current]
    for key, attempt in saved["attempts"].items():
        if "draft" not in attempt or (not saved["registered_at"] and not attempt.get("owner_feedback")
                                     and record["registered_at"]):
            continue
        recipients = attempt["recipients"]
        delivery_key = key.partition("/")[0]
        saved_producer = (staff.StaffId(recipients[-1]) if recipients else
                          the_list.image_answer_producer(item, delivery_key) if isinstance(item, ListItem) else producer)
        pending = pending_answer_recipients(attempt, expected=answer_recipients(owner, saved_producer))
        draft = attempt["draft"]
        round_id = html.escape(str(draft.round_id), quote=True)
        match = (f' data-answer-action="{draft.action}" data-answer-round="{round_id}"'
                 + f' data-answer-digest="{draft.words_digest}"')
        routes.append(route(saved_producer, pending, match)[1])
    return receiver, ''.join(routes)


@dataclass
class AnswerPageStatus:
    confirmed: dict[str, list[image_store.DraftMatch]] = field(default_factory=dict)
    waits: dict[str, tuple[tuple[str, send_result.HandoffWait], ...]] = field(default_factory=dict)

    def include(self, identity: str, token: str, attempt: image_store.MockupsFeedbackAttempt) -> None:
        if waits := attempt.get("waits"):
            self.waits[identity] = tuple(dict.fromkeys((*self.waits.get(identity, ()), *waits.items())))
        if "draft" in attempt and not image_store.answer_needs_delivery(attempt):
            self.confirmed.setdefault(token, []).append(attempt["draft"])


@dataclass(frozen=True)
class PendingFeedbackIndex:
    pending: dict[str, image_store.MockupsFeedback]
    status: AnswerPageStatus
    unread: tuple[str, ...] = ()

    @cached_property
    def confirmed_attribute(self) -> str:
        return html.escape(json.dumps(self.status.confirmed), quote=True)

    def saved_answers(self, directory: Path, token: str) -> PendingFeedbackIndex:
        """Recognize a saved answer while its delivery is still pending."""
        if not self.pending:
            return self
        pending: dict[str, image_store.MockupsFeedback] = {}
        status = AnswerPageStatus({key: drafts.copy() for key, drafts in self.status.confirmed.items()},
                                  self.status.waits)
        for identity, saved in self.pending.items():
            attempts: dict[str, image_store.MockupsFeedbackAttempt] = {}
            for key, attempt in saved["attempts"].items():
                if not _answer_receipt(directory, identity, key).is_file():
                    attempts[key] = attempt
                elif "draft" in attempt:
                    status.confirmed.setdefault(request_token(token, identity), []).append(attempt["draft"])
            if attempts:
                pending[identity] = {**saved, "attempts": attempts}
        return PendingFeedbackIndex(pending, status)


def _index_feedback(directory: Path, token: str, identities: Iterable[str],
                    pending: dict[str, image_store.MockupsFeedback], status: AnswerPageStatus) -> dict[str, str]:
    errors: dict[str, str] = {}
    for identity in identities:
        try:
            saved = image_store.read_page_answers(directory, identity)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as error:
            errors[identity] = str(error)
            continue
        image_token = request_token(token, identity)
        for attempt in saved["attempts"].values():
            status.include(identity, image_token, attempt)
        attempts = {key: answer for key, answer in saved["attempts"].items()
                    if image_store.answer_needs_delivery(answer)}
        if attempts:
            pending[identity] = {**saved, "attempts": attempts}
    return errors


@lru_cache(maxsize=4)
def _saved_feedback(directory: Path, token: str,
                    revisions: tuple[image_store.MockupsFeedbackRevision, ...]) -> PendingFeedbackIndex:
    pending: dict[str, image_store.MockupsFeedback] = {}
    status = AnswerPageStatus()
    unread = _index_feedback(directory, token, (revision.identity for revision in revisions), pending, status)
    return PendingFeedbackIndex(pending, status, tuple(unread))


def page_feedback(directory: Path, token: str) -> tuple[PendingFeedbackIndex, dict[str, str]]:
    saved = _saved_feedback(directory, token, image_store.mockups_feedback_revisions(directory))
    if not saved.unread:
        return saved, {}
    # A file can become readable while the directory stamp stays the same.
    pending = saved.pending.copy()
    status = AnswerPageStatus(saved.status.confirmed.copy(), saved.status.waits.copy())
    errors = _index_feedback(directory, token, saved.unread, pending, status)
    return PendingFeedbackIndex(pending, status), errors


WAIT_WORDS: Mapping[send_result.HandoffWait, str] = MappingProxyType({
    send_result.HandoffWait.RESUME: "is paused. It gets your message when it resumes.",
    send_result.HandoffWait.BATCH: "gets your message with its next group of messages.",
    send_result.HandoffWait.QUEUED: "is offline. It gets your message when it is online again.",
    send_result.HandoffWait.HELD: "does not have your message yet.",
})


def _wait_text(members: staff.StaffSnapshot, waits: Iterable[tuple[str, send_result.HandoffWait]]) -> str:
    return "\n".join(f"{members.page_name(recipient)} {WAIT_WORDS[wait]}" for recipient, wait in waits)


def _saved_attempt_html(identity: str, answer: image_store.MockupsFeedbackAttempt, members: staff.StaffSnapshot) -> str:
    if "display" not in answer:
        raise ValueError(f"{identity}: missing Mockups answer words")
    words = pasted_image.render_words(answer["display"].read(), html.escape)
    waits = _wait_text(members, answer.get("waits", {}).items())
    status = html.escape("\n".join(filter(None, (waits, ANSWER_PENDING))))
    return (f'<section data-saved-image-answer><p class="image-answer-words">{words}</p>'
            + f'<p role="status" data-image-answer-pending="{identity}">{status}</p></section>')


@dataclass(frozen=True)
class PendingRemovedAnswers:
    heading: str
    attempts: str


def _pending_answer_sections(index: PendingFeedbackIndex, members: staff.StaffSnapshot,
                             registered: set[str], held: frozenset[str],
                             unreadable: set[str], linked: str, unavailable: set[str],
                             ) -> dict[str, PendingRemovedAnswers]:
    sections: dict[str, PendingRemovedAnswers] = {}
    for identity, saved in index.pending.items():
        if identity in registered or identity in held:
            continue
        label = "Unreadable picture" if identity in unreadable else "Removed picture"
        picture_status = f"{label} {identity}"
        heading = saved.get("heading")
        details = (_card_heading(heading) + f'<p>{picture_status}</p>' if heading is not None
                   else _card_heading({"title": picture_status, "look_for": []}))
        attempts = _saved_attempts_html(saved, members, unavailable)
        if attempts or identity == linked and identity in unreadable:
            sections[identity] = PendingRemovedAnswers(details, attempts)
    if linked in unreadable and linked not in registered and linked not in held and linked not in sections:
        heading = _card_heading({"title": f"Unreadable picture {linked}", "look_for": []})
        sections[linked] = PendingRemovedAnswers(heading, "")
    return sections


def _saved_attempts_html(saved: image_store.MockupsFeedback, members: staff.StaffSnapshot, unavailable: set[str]) -> str:
    identity = saved["id"]
    sections: list[str] = []
    for answer in saved["attempts"].values():
        try:
            sections.append(_saved_attempt_html(identity, answer, members))
        except (OSError, ValueError):
            unavailable.add(f'answers for image {identity}')
    return "".join(sections)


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
           handled_answers: Callable[[int], tuple[str, ...]] | None = None, linked_image: str = "") -> bytes:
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
    suppress_drafts = {request_token(token, identity) for identity in held}
    cards: list[str] = []
    list_records = ImageListRecords()
    directory = images_root(root)
    unavailable: set[str] = set()
    unreadable: set[str] = set()
    linked_request = linked_image if image_store.IDENTITY.fullmatch(linked_image) else ""
    linked_destination = ""
    if linked_request:
        try:
            destination = image_store.page_picture_link_destination(directory, linked_request)
        except image_store.PictureRecordReadError as error:
            linked_destination = error.identity
            unreadable.add(error.identity)
            unavailable.add(f'image {error.identity}')
        else:
            if isinstance(destination, image_store.LivePicture):
                linked_destination = destination.identity
            elif destination is image_store.PictureUnavailable.REPLACEMENT_UNAVAILABLE:
                unavailable.add(f'replacement for image {linked_request}')
    if linked_destination and _has_saved_answer(directory, linked_destination):
        linked_destination = ""
    answer_index, answer_errors = page_feedback(directory, token)
    answer_index = answer_index.saved_answers(directory, token)
    for identity, error in answer_errors.items():
        if identity not in held:
            print(f"review-links images: {error}", file=sys.stderr)
            unavailable.add(f'answers for image {identity}')
    registered = records(root, unavailable=unavailable, unreadable=unreadable)
    for record in registered:
        identity = record["id"]
        image_token = request_token(token, identity)
        if identity in held:
            continue
        try:
            review = image_review(status, record, list_records)
            visible = review.visible()
            saved = answer_index.pending.get(identity)
            attempts = _saved_attempts_html(saved, members, unavailable) if saved is not None else ""
            if not visible and review.open_questions:
                suppress_drafts.add(image_token)
            if visible or review.open_questions and attempts:
                cards.append(card(record, token, members, rows, names, open_questions=review.open_questions,
                                  directory=directory, list_records=list_records, saved_attempts=attempts,
                                  editable=visible))
            elif review.open_questions:
                waiting.append(identity)
            elif identity == linked_destination:
                cards.append(card(record, token, members, rows, names, linked_picture=True,
                                  list_records=list_records, removed_attempts=attempts))
            elif attempts:
                cards.append(f'<article data-removed-image="{identity}">'
                             + _card_heading(record) + attempts + '</article>')
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            unavailable.add(f'image {identity}')
    registered_ids = {record["id"] for record in registered}
    pending_answers = _pending_answer_sections(answer_index, members, registered_ids, held, unreadable,
                                              linked_destination, unavailable)
    if linked_destination and linked_destination not in registered_ids and linked_destination not in unreadable:
        folder = directory / linked_destination
        try:
            if image_store.is_removed(folder):
                record = image_store.read_record(folder)
                pending = pending_answers.get(linked_destination)
                cards.append(card(record, token, members, rows, names, linked_picture=True, list_records=list_records,
                                  removed_attempts=pending.attempts if pending is not None else ""))
                _ = pending_answers.pop(linked_destination, None)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            unavailable.add(f'image {linked_destination}')
    for identity, pending in pending_answers.items():
        history = ""
        if identity not in unreadable:
            try:
                history = question_history_html(image_store.read_record(directory / identity), NO_OPEN_QUESTIONS)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, KeyError, RecursionError):
                unavailable.add(f'image {identity}')
        linked_id = f' id="image-{identity}"' if identity == linked_destination else ''
        cards.append(f'<article data-removed-image="{identity}"{linked_id}>'
                     + pending.heading + history + pending.attempts + '</article>')
    read_status = ('<p role="status">Unavailable sources · ' + html.escape(', '.join(sorted(unavailable)))
                   + '. <button type="button" data-retry-image-read>Retry</button></p>') if unavailable else ''
    waits = {identity: _wait_text(members, saved) for identity, saved in answer_index.status.waits.items()
             if identity not in held}
    refresh_seconds = settings.number("page_refresh_seconds")
    waiting_text = page_frame.QUESTION_WAITING.format(owner_role="owner")
    request_timeout = settings.whole("page_request_timeout_seconds")
    content = (STYLE + page_frame.title("Mockups", "images", SCRIPT_VERSION)
               + page_frame.action_failure("image-action-failure")
               + f'<p hidden data-image-waiting role="status">{waiting_text}</p>'
               + '<div data-image-layout><nav data-image-groups data-page-top-offset aria-label="Image groups"></nav>'
               + f'<div><div data-images data-refresh-seconds="{refresh_seconds}"'
               + f' data-linked-image-request="{linked_request}" data-linked-image="{linked_destination}"'
               + f' data-handled-answers="{" ".join(handled)}"'
               + f' {card_motion.attributes()} data-request-timeout-seconds="{request_timeout}"'
               + f' data-suppress-drafts="{" ".join(sorted(suppress_drafts))}"'
               + f' data-confirmed-drafts="{answer_index.confirmed_attribute}"'
               + f' data-answer-waits="{html.escape(json.dumps(waits), quote=True)}"'
               + f' data-waiting-images="{" ".join(waiting)}">'
               + f'{read_status}{"".join(cards)}</div><p hidden data-empty></p></div></div>'
               + '<template data-image-draft-template><article data-image-draft><h2 class="image-title"></h2>'
               + _answer_form("", "", "", rows, question=False) + '</article></template>'
               + '<noscript>Enable JavaScript to answer on an image.</noscript>'
               + f'<script>{SCRIPT}</script>')
    return page_frame.complete_detail(page_frame.rendered(
        change_page.document(content, "Mockups"), started, read_at, sequence=sequence))


def image_form(body: str, token: str) -> tuple[str, str, dict[str, list[str]]]:
    fields = parse_qs(body, keep_blank_values=True, strict_parsing=True)
    # A page loaded before Send feedback existed posts only the image and its token, which means delete.
    if not {"image", "token"} <= set(fields) <= {
            "image", "token", "feedback", "action", "feedback_round", "retry_key", "draft_action", "question_request",
            "producer", "recipients", "receiver", "owner_reference"} or any(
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
    if (action not in ACTIONS or ("question_request" in fields and action != "question") or ("producer" in fields and action not in ANSWERS)
            or ({"recipients", "receiver"} & fields.keys() and action != "retry" and action not in ANSWERS)):
        raise question_record.AnswerRefused("use the form on this page")
    return identity, action, fields


@overload
def submit(root: Path, body: str, status: change_page.DeliveryStatus, *, save_only: Literal[False] = False
           ) -> change_page.MessageDelivery | change_page.NoMessageDelivery | ImageAnswerSent: ...


@overload
def submit(root: Path, body: str, status: change_page.DeliveryStatus, *, save_only: Literal[True]
           ) -> change_page.MessageDelivery | change_page.NoMessageDelivery | ImageAnswerSent | SavedImageAnswer: ...


def submit(root: Path, body: str, status: change_page.DeliveryStatus, *, save_only: bool = False
           ) -> change_page.MessageDelivery | change_page.NoMessageDelivery | ImageAnswerSent | SavedImageAnswer:
    """Save a question or an answer, or delete the picture."""
    token = console_token(root)
    identity, action, fields = image_form(body, token)
    shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading = ImageRecipientReading.CURRENT
    if "recipients" in fields:
        recipients = cast(object, json.loads(fields["recipients"][0]))
        if not isinstance(recipients, list) or not all(
                isinstance(recipient, str) for recipient in cast(list[object], recipients)):
            raise question_record.AnswerRefused("use the form on this page")
        shown_recipients = tuple(staff.StaffId(recipient) for recipient in cast(list[str], recipients))
    shown_receiver = fields["receiver"][0] if "receiver" in fields else ImageRecipientReading.CURRENT
    if action in ("retry", "check"):
        required = {"image", "token", "action", "retry_key"}
        if not required <= fields.keys() or not fields["retry_key"][0]:
            raise question_record.AnswerRefused("use the Retry button on this page")
        draft_fields = fields.keys() - required - {"recipients", "receiver"}
        draft_action = fields.get("draft_action", [""])[0]
        draft = None
        if action == "check" and fields.keys() != required:
            raise question_record.AnswerRefused("invalid send check")
        if draft_fields:
            if (not {"draft_action", "feedback"} <= draft_fields <= {"draft_action", "feedback", "feedback_round"}
                    or draft_action not in ANSWERS):
                raise question_record.AnswerRefused("use the Retry button on this page")
            draft = _AnswerDraft(draft_action, fields["feedback"][0].strip(), fields.get("feedback_round", [None])[0])
        return send_answer(root, identity, action, "", retry_key=fields["retry_key"][0], draft=draft,
                           shown_recipients=shown_recipients, shown_receiver=shown_receiver, check_only=action == "check")
    if "retry_key" in fields or "draft_action" in fields:
        raise question_record.AnswerRefused("use the form on this page")
    if action == 'question':
        return ask_question(root, identity, fields.get('feedback', [''])[0], status,
                            attempt=fields.get('question_request', [''])[0])
    if action in ANSWERS:
        round_id = fields["feedback_round"][0] if "feedback_round" in fields else None
        producer = staff.StaffId(fields["producer"][0]) if "producer" in fields else ImageRecipientReading.CURRENT
        signed = fields.get("owner_reference", [""])[0]
        owner_reference = _read_owner_reference(token, identity, signed) if signed else None
        feedback = fields.get("feedback", [""])[0].strip()
        if save_only:
            return save_answer(root, identity, action, feedback, round_id, producer, shown_recipients,
                               shown_receiver, owner_reference)
        return send_answer(root, identity, action, feedback, round_id=round_id, shown_producer=producer,
                           shown_recipients=shown_recipients, shown_receiver=shown_receiver,
                           owner_reference=owner_reference)
    try:
        delete(root, identity)
    except ValueError as error:
        raise question_record.AnswerRefused(str(error)) from error
    return change_page.NoMessageDelivery()


def ask_question(root: Path, identity: str, words: str, status: change_page.DeliveryStatus, *, attempt: str = ""
                 ) -> change_page.MessageDelivery | change_page.NoMessageDelivery:
    store = image_store.ImageQuestionStore(images_root(root))
    folder = store.folder(identity)
    record = image_store.read_record(folder)
    if "list_item" in record:
        item = record["list_item"]
        # TEMPORARY: removed in List 2973 phase 4
        reserved = tuple(question["question_id"] for question in record.get("questions", []))
        return list_question_delivery.ask_work(linked_image_keeper(record, item), item, f"image/{identity}",
                                               staff.StaffId(record["owner"]), words, status,
                                               attempt=attempt, reserved_questions=reserved)
    target = change_page.image_question_target(folder / image_store.RECORD, record)
    return page_question.ask(store, target, words, status)


class ImageReplyStore(image_store.ImageQuestionStore):
    @override
    def set_answer(self, item: str, question_id: str, answer: question_record.Answer) -> None:
        key = console_text.key_for_identity("reply", f"image/{item}/{question_id}")
        # List 2495: an answer to a question of nate saves at the first call, in its simple form when it fails.
        answer = replace(answer, text=console_text.settle(
            answer.text, "reply", key=key, prepare_rewrite=lambda draft: replace(draft, text=draft.text.strip())).words)
        super().set_answer(item, question_id, answer)
        console_text.clear_refusal(key)


def answer_question(root: Path, identity: str, question_id: str, text: str) -> None:
    # TEMPORARY: removed in List 2973 phase 4
    result = page_question.answer(ImageReplyStore(images_root(root)), identity, question_id, text)
    if isinstance(result, page_question.AnswerRefused):
        raise question_record.AnswerRefused(result.reason)
    file_exchange = cast(Callable[[Path, str], None],
                         import_module("scripts.review_links.answer_sources").file_saved_picture)
    file_exchange(root, identity)


def feedback_message(feedback: str) -> str:
    """Keep a pasted image reference on its own line."""
    separator = "\n" if feedback.startswith(pasted_image.LINE_PREFIX) else " "
    return "Feedback:" + separator + feedback


def picture_request(answer: str, feedback: str) -> tuple[str, ...]:
    """Send Feedback asks for a new picture; words with Approved ask for one when they imply a change."""
    if answer == "feedback":
        return (NEW_PICTURE_REQUEST,)
    return (change_page.PICTURE_CHANGE_LINE,) if feedback else ()


def answer_message(record: image_store.ImageRecord, answer: str, feedback: str) -> str:
    """Build the answer for a current picture."""
    origin = f"http://{review_link.link_host()}:{conf.read('review_links').whole('server_port')}"
    return "\n".join((
        ANSWER_PREFIX + ANSWERS[answer],
        *((feedback_message(feedback),) if feedback else ()),
        *(f"{label or 'Image'}: {origin}{image_path(record, file)}" for label, file in shown_files(record)),
        f"Title: {record['title']}", *image_store.look_for_message_lines(record), f"For: {record['subject']}",
        *((f"List item: {record['list_item']}",) if "list_item" in record else ()),
        *picture_request(answer, feedback)))


def answered_question_ids(record: image_store.ImageRecord) -> set[str]:
    # TEMPORARY: removed in List 2973 phase 4
    return {question["question_id"] for question in record.get("questions", []) if question["answer"] is not None}


def _image_answers(directory: Path, record: image_store.ImageRecord) -> image_store.ImageAnswers:
    try:
        answers = image_store.read_answers(directory, record["id"])
    except FileNotFoundError:
        return image_store.new_answers(record)
    return _answers_for_record(answers, record)


def _answers_for_record(answers: image_store.ImageAnswers, record: image_store.ImageRecord) -> image_store.ImageAnswers:
    if not answers["registered_at"]:
        return {**answers, **image_store.new_answers(record), "attempts": answers["attempts"]}
    _check_answer_registration(answers, record)
    answers["heading"] = {"title": record["title"], "look_for": record["look_for"]}
    return answers


def _check_answer_registration(saved: image_store.ImageReference, record: image_store.ImageRecord) -> None:
    if saved["registered_at"] != record["registered_at"] or saved["owner"] != record["owner"]:
        raise ValueError("This picture has a different registration.")


class _PictureRouteChanged(Exception):
    """The displayed route differs from the current route."""


class AnswerPictureIssue(Enum):
    MISSING = "missing"
    UNREADABLE = "unreadable"


def _answer_picture(folder: Path) -> image_store.ImageRecord | AnswerPictureIssue:
    try:
        return image_store.read_record(folder)
    except FileNotFoundError:
        return AnswerPictureIssue.MISSING
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return AnswerPictureIssue.UNREADABLE


def _saved_list_producer(list_records: ImageListRecords, saved: image_store.ImageAnswers,
                         key: str) -> staff.StaffId | None:
    if item_id := saved.get("list_item"):
        item = list_records.read(saved, item_id)
        if isinstance(item, ListItem):
            delivery_key = key.partition("/")[0]
            for entry in reversed(item.log):
                if isinstance(entry, ImageAnswerChange) and entry.key == delivery_key:
                    return entry.producer
    return None


def _answer_words(identity: str, action: str, feedback: str) -> str:
    heading = f"Image {identity}: {ANSWERS[action]}"
    return heading + "\n" + feedback if feedback else heading


def _picture_answer(directory: Path, identity: str, answer: str, feedback: str, round_id: str | None,
                    retry_key: str | None, shown_producer: staff.StaffId | ImageRecipientReading,
                    shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading,
                    shown_receiver: str | ImageRecipientReading, owner_reference: image_store.ImageAnswers | None,
                    *, check_only: bool, draft: _AnswerDraft | None = None
                    ) -> tuple[str, image_store.ImageAnswers]:
    """Save the words and route before delivery."""
    folder = directory / identity
    try:
        saved = image_store.read_answers(directory, identity)
    except FileNotFoundError:
        saved = None
    picture = _answer_picture(folder)
    record = None if isinstance(picture, AnswerPictureIssue) else picture
    if saved is None:
        saved = (image_store.new_answers(record) if record is not None else owner_reference
                 or {"id": identity, "owner": mockups_owner(), "registered_at": "", "attempts": {}})
    if record is not None:
        saved = _answers_for_record(saved, record)
        if image_store.is_removed(folder):
            record = None

    attempts = saved["attempts"]
    if retry_key is not None:
        if retry_key not in attempts:
            raise question_record.AnswerRefused("no saved answer for this picture")
        key = retry_key
    else:
        draft = _AnswerDraft(answer, feedback, round_id)
        delivery_key = draft.key(folder, saved["registered_at"])
        receipt_key = f"{delivery_key}/{round_id}" if round_id is not None else delivery_key
        key = receipt_key if receipt_key in attempts or (delivery_key not in attempts and record is None) else delivery_key
        if key not in attempts and saved["registered_at"]:
            old_key = draft.key(folder, "")
            old_receipt = f"{old_key}/{round_id}" if round_id is not None else old_key
            for candidate in (old_receipt, old_key):
                if candidate in attempts and attempts[candidate].get("owner_feedback"):
                    key = candidate
                    break

    owner_feedback = record is None
    new_attempt = key not in attempts
    if new_attempt:
        previous: set[str] = set()
        message = ""
        words = _answer_words(identity, answer, feedback)
        if record is not None:
            # Keep the question round from before the answer store moved.
            legacy = folder / (".review-link-feedback-" + key.removeprefix("review:"))
            try:
                previous = set(legacy.read_text(encoding="utf-8").splitlines())
            except FileNotFoundError:
                previous = answered_question_ids(record)
                owner_feedback = ("feedback_at" in record
                                  or round_id is not None and round_id != feedback_round(previous))
                if owner_feedback and round_id is not None:
                    key += f"/{round_id}"
            message = answer_message(record, answer, feedback)
        attempts[key] = {"message": message, "words": words, "answered": sorted(previous),
                         "recipients": [], "confirmed": []}
        if not owner_feedback and "list_item" in saved:
            image_store.write_answers(directory, saved)
    else:
        atomic_file.sync_folder(directory)

    attempt = attempts[key]
    if check_only and not attempt.get("pending") and (not attempt["recipients"] or pending_answer_recipients(attempt)):
        raise question_record.AnswerRefused("This send needs a manual retry.")
    owner = staff.StaffId(saved["owner"])
    members = staff.snapshot()

    def check_shown_route(producer: staff.StaffId) -> None:
        recipients = answer_recipients(owner, producer)
        if (shown_producer is not ImageRecipientReading.CURRENT and shown_producer != producer
                or shown_recipients is not ImageRecipientReading.CURRENT and shown_recipients != recipients
                or shown_receiver is not ImageRecipientReading.CURRENT
                and shown_receiver != change_browser.receiver_field(ImageAnswerRoute.resolve(members, recipients).receiver)):
            raise _PictureRouteChanged()

    if not attempt["recipients"]:
        producer = owner
        list_item = saved.get("list_item")
        if record is None and not new_attempt:
            # A List write can finish before the picture answer records its recipients.
            original = _saved_list_producer(ImageListRecords(), saved, key)
            if original is not None:
                producer = original
                owner_feedback = False
        if not owner_feedback and record is not None:
            prepared = False

            def prepare(producer: staff.StaffId) -> None:
                nonlocal prepared
                check_shown_route(producer)
                prepared = True

            try:
                if list_item is None:
                    prepare(owner)
                else:
                    if "words" not in attempt:
                        if draft is None or not draft.matches(folder, saved, attempt, key.partition("/")[0]):
                            # Empty recipients keep the attempt available for a retry with the original draft.
                            return key, saved
                        attempt["words"] = _answer_words(identity, draft.action, draft.words)
                    keeper = linked_image_keeper(saved, list_item)
                    approved = attempt["message"].partition("\n")[0] == ANSWER_PREFIX + ANSWERS["approved"]
                    producer = the_list.save_image_answer(
                        keeper, list_item, key.partition("/")[0], attempt["words"],
                        image_id=identity, approved=approved, prepare=prepare)
                    saved["list_keeper"] = keeper
            except _PictureRouteChanged:
                owner_feedback = True
            except (list_records.ListError, FileNotFoundError) as error:
                if prepared:
                    raise AnswerNotSent(f"Could not save the answer on {list_item}: {error}. Try again.") from error
                owner_feedback = True
            except OSError as error:
                raise AnswerNotSent(f"Could not save the answer on {list_item}: {error}. Try again.") from error
        if owner_feedback and "words" in attempt:
            heading, _, words = attempt["words"].partition("\n")
            lines = [f"{ANSWER_PREFIX}Feedback on picture {identity}."]
            if record is None:
                issue = "is unreadable" if picture is AnswerPictureIssue.UNREADABLE else "was removed"
                lines.append(f"Picture {identity} {issue}.")
            if title := saved.get("heading"):
                lines.append("Title: " + title["title"])
            if words:
                lines.append(feedback_message(words))
            elif heading.endswith(ANSWERS["approved"]):
                lines.append(ANSWERS["approved"])
            attempt["message"] = "\n".join(lines)
        if owner_feedback:
            attempt["owner_feedback"] = True
            producer = owner
        attempt["recipients"] = list(answer_recipients(owner, producer))
        image_store.write_answers(directory, saved)
    return key, saved


def _recipient_name(members: staff.StaffSnapshot, identity: str) -> str:
    return members.page_name(identity)


@dataclass(frozen=True)
class ImageDeliveryAddress:
    value: str
    owned: bool = False


@dataclass(frozen=True)
class UnavailableImageRecipient:
    reason: str


def _legacy_image_delivery_address(members: staff.StaffSnapshot, row: staff.StaffRow
                                   ) -> ImageDeliveryAddress | UnavailableImageRecipient:
    if isinstance(row.exited, staff.Exited):
        return UnavailableImageRecipient(f"{row.name} has stopped.")
    if base_kind(row.kind) == "worker":
        address = f"session:{row.current_session}"
        from scripts.message import roster, send

        participants = roster.MessageParticipants(frozenset({row.current_session}))
        observed = roster.roster(os.environ, roster.ThisMachine(), membership=members, participants=participants)
        matches = send.matching_recipients(address, send.LocalThenPeer(), observed, membership=members)
        if isinstance(matches, send.RecipientMatches) and len(matches.entries) == 1:
            entry = matches.entries[0]
            if roster.is_closed_or_stopped_worker(entry):
                return UnavailableImageRecipient(f"{row.name} is unavailable ({entry.status}).")
        return ImageDeliveryAddress(address)
    return ImageDeliveryAddress(f"{STAFF_PREFIX}{row.id}")


def _image_delivery_address(members: staff.StaffSnapshot, recipient: staff.StaffId, key: str,
                            *, waiting: bool) -> ImageDeliveryAddress | UnavailableImageRecipient:
    row = members.by_id(recipient)
    if row is None:
        return UnavailableImageRecipient(f"{recipient} has no staff record.")
    if is_test_kind(row.kind):
        members = staff.authority_snapshot()
    owner = page_frame.console_owner(members, recipient)
    if isinstance(owner, staff.LegacyOwner):
        return _legacy_image_delivery_address(members, owner.row)
    if (isinstance(owner, staff.StaffOwner)
            or not waiting and isinstance(owner, (staff.OwnerFenced, staff.OwnerStopped))
            and staff.delivery_recorded(recipient, key)):
        return ImageDeliveryAddress(f"{STAFF_PREFIX}{recipient}", owned=True)
    return UnavailableImageRecipient(owner.reason)


def _image_delivery_key(key: str, recipient: str, attempt: image_store.ImageAnswer) -> str:
    return f"{key}:fallback:{recipient}" if recipient in attempt.get("redirected", {}) else key


def _image_delivery_routes(directory: Path, saved: image_store.ImageAnswers, attempt: image_store.ImageAnswer,
                           key: str, *, recheck_waits: bool) -> dict[staff.StaffId, ImageDeliveryAddress]:
    members = staff.snapshot()
    waits = attempt.get("waits", {})
    routes: dict[staff.StaffId, ImageDeliveryAddress] = {}
    confirmed = set(attempt["confirmed"])
    recipients = tuple(staff.StaffId(recipient) for recipient in attempt["recipients"])
    redirected = attempt.get("redirected", {}).copy()
    changed = False
    for recipient in recipients:
        if recipient in confirmed and not (recheck_waits and recipient in waits):
            continue
        address = _image_delivery_address(members, recipient, _image_delivery_key(key, recipient, attempt),
                                          waiting=recipient in waits)
        if isinstance(address, ImageDeliveryAddress):
            _ = routes.setdefault(recipient, address)
            continue
        producer = recipients[-1]
        if producer == recipient and len(recipients) == 1 and (item_id := saved.get("list_item")):
            item = ImageListRecords().read(saved, item_id)
            if isinstance(item, ListItem):
                producer = item.producer
        # With no producer and no page owner set, the answer stays with its recipient for a retry.
        fallback = (producer if producer != recipient else mockups_owner()) or recipient
        attempt["recipients"].remove(recipient)
        confirmed.discard(recipient)
        _ = waits.pop(recipient, None)
        prior_reason = redirected.pop(recipient, "")
        changed = True
        if fallback in confirmed:
            continue
        target = _image_delivery_address(members, fallback, key, waiting=False)
        if isinstance(target, UnavailableImageRecipient):
            # The Mockups page owner route takes the last answer; a retry sends it when the route has a row again.
            owner = review_submissions.page_owner("images", conf.read("console"), members)
            fallback = owner.id if isinstance(owner, staff.StaffRow) else fallback
            target = ImageDeliveryAddress(f"{STAFF_PREFIX}{fallback}") if isinstance(owner, staff.StaffRow) else target
        if fallback not in attempt["recipients"]:
            attempt["recipients"].append(fallback)
        _ = waits.pop(fallback, None)
        redirected[fallback] = " ".join(filter(None, (redirected.get(fallback), prior_reason, address.reason)))
        if isinstance(target, ImageDeliveryAddress):
            routes[fallback] = target
    if changed:
        attempt["confirmed"] = sorted(confirmed)
        attempt["redirected"] = redirected
        image_store.write_answers(directory, saved)
    return routes


@dataclass(frozen=True)
class ImageAnswerDelivery(change_page.OutboundReviewMessage):
    routes: Mapping[staff.StaffId, ImageDeliveryAddress] = field(kw_only=True)
    redirected: Mapping[str, str] = field(default_factory=dict[str, str])
    prior_waits: Mapping[str, send_result.HandoffWait] = field(default_factory=dict[str, send_result.HandoffWait])
    waits: dict[staff.StaffId, send_result.HandoffWait] = field(default_factory=dict, compare=False)
    final_failures: set[staff.StaffId] = field(default_factory=set, compare=False)

    @override
    def send(self, recipient: staff.StaffId, sender: str, key: str) -> change_page.DeliveryOutcome:
        self.final_failures.discard(recipient)
        address = self.routes[recipient]
        message = self.text
        if reason := self.redirected.get(recipient):
            key = f"{key}:fallback:{recipient}"
            message += "\n\nMockups sent this feedback to you because a recipient is unavailable. " + reason
        try:
            result = change_page.send_message(
                address.value, sender, message, key=key, recipient_key=recipient,
                staff_delivery=address.owned,
                unread_handoff_pending=recipient in self.prior_waits,
                on_handoff=lambda wait: self.waits.__setitem__(recipient, wait))
        except change_page.FinalSendFailure:
            if address.owned and staff.delivery_recorded(recipient, key):
                return change_page.DeliveryUnconfirmed()
            self.final_failures.add(recipient)
            raise
        if result == "pending":
            return change_page.DeliveryUnconfirmed()
        return change_page.DeliveryConfirmed(already_accepted=result == "skipped")


def _answer_receipt(directory: Path, identity: str, key: str) -> Path:
    return directory / f".review-link-image-receipt-{identity}-{hashlib.sha256(key.encode()).hexdigest()}"


def _has_saved_answer(directory: Path, identity: str) -> bool:
    try:
        answers = image_store.read_page_answers(directory, identity)
    except FileNotFoundError:
        return False
    except (OSError, ValueError, RecursionError):
        # The page reports index errors. Do not restore a hidden card on an uncertain read.
        return True
    return any(_answer_receipt(directory, identity, key).is_file() for key in answers["attempts"])


def _close_answered_picture(directory: Path, saved: image_store.ImageAnswers, key: str) -> bool:
    """Retire the answered round. Return whether the picture still has a round to answer."""
    folder = directory / saved["id"]
    record = _answer_picture(folder)
    if isinstance(record, AnswerPictureIssue) or image_store.is_removed(folder) or "feedback_at" in record:
        return False
    attempt = saved["attempts"][key]
    if (attempt.get("owner_feedback") or record["registered_at"] != saved["registered_at"]
            or record["owner"] != saved["owner"] or answered_question_ids(record) - set(attempt["answered"])):
        return True
    record["feedback_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    image_store.write_record(folder, record)
    return False


def save_answer(root: Path, identity: str, answer: str, feedback: str, round_id: str | None,
                shown_producer: staff.StaffId | ImageRecipientReading,
                shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading,
                shown_receiver: str | ImageRecipientReading, owner_reference: image_store.ImageAnswers | None,
                ) -> SavedImageAnswer:
    """Save the answer and claim its first delivery before replying."""
    if answer == "feedback" and not feedback:
        raise question_record.AnswerRefused("enter feedback")
    directory = images_root(root)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with file_lock.exclusive(directory / LOCK):
            key, saved = _picture_answer(directory, identity, answer, feedback, round_id, None,
                                         shown_producer, shown_recipients, shown_receiver, owner_reference,
                                         check_only=False)
            receipt = _answer_receipt(directory, identity, key)
            keep_picture = _close_answered_picture(directory, saved, key)
            if receipt.is_file():
                atomic_file.sync_folder(directory)
                return SavedImageAnswer(directory, identity, key, keep_picture, None)
            claim = file_lock.take_exclusive(receipt.with_suffix(".lock"))
            try:
                atomic_file.write_locked_atomic(receipt, b"saved", mode=0o600)
            except BaseException:
                if isinstance(claim, file_lock.ExclusiveLock):
                    claim.release()
                raise
    except OSError as error:
        raise AnswerNotSent(f"Could not save the picture answer: {error}. Try again.") from error
    return SavedImageAnswer(directory, identity, key, keep_picture,
                            claim if isinstance(claim, file_lock.ExclusiveLock) else None)


def saved_question_id(root: Path, identity: str, words: str) -> str:
    """Recover the question when a restart supplies only the words receipt."""
    record = image_store.read_record(images_root(root) / identity)
    if "list_item" in record:
        item = list_records.load(linked_image_keeper(record, record["list_item"]), record["list_item"])
        record = _with_questions(record, _picture_questions(record, item))
    for row in reversed(record.get("questions", [])):
        if row["words"] == words:
            return row["question_id"]
    raise ValueError("The image has no matching question.")


def attach_question_picture(root: Path, identity: str, question: str, key: str, line: str) -> image_store.ImageRecord:
    directory = images_root(root)
    with file_lock.exclusive(directory / LOCK):
        record = image_store.read_record(directory / identity)
        lines = record.setdefault("question_pictures", {}).setdefault(question, {})
        if key not in lines:
            lines[key] = line
            image_store.write_record(directory / identity, record)
        return record


def attach_answer_picture(root: Path, identity: str, key: str, line: str) -> tuple[staff.StaffId, ...]:
    """Add the line to the answer. Return each recipient that already got the answer without it."""
    directory = images_root(root)
    lock = _answer_receipt(directory, identity, key).with_suffix(".lock")
    with file_lock.exclusive(lock), file_lock.exclusive(directory / LOCK):
        answers = image_store.read_answers(directory, identity)
        attempt = answers["attempts"][key]
        sent = attempt.setdefault("picture_recipients", {})
        if line not in sent:
            attempt["message"] += "\n" + line
            sent[line] = [recipient for recipient in attempt["recipients"] if recipient in attempt["confirmed"]
                          or attempt.get("pending") or recipient in attempt.get("waits", {})]
            image_store.write_answers(directory, answers)
        return tuple(staff.StaffId(recipient) for recipient in sent[line])


def deliver_saved_answer(saved: SavedImageAnswer) -> None:
    """Send the saved answer after the response leaves the handler."""
    try:
        _ = _deliver_answer(saved.directory, saved.identity, saved.key)
    finally:
        saved.release()


def _queue_image_alert(directory: Path, identity: str, key: str, owner: staff.StaffId,
                       failures: list[change_page.DeliveryFailure]) -> bool:
    """Save the alert before a successful fallback can retire the answer."""
    if not failures:
        return False
    receipt = _answer_receipt(directory, identity, key)
    pending = receipt.with_suffix(".alert")
    if pending.exists() or not receipt.is_file() or receipt.read_bytes() != b"saved":
        return False
    message = "\n".join((f"Mockups could not deliver the answer for picture {identity}.",
                         *(f"{failure.recipient} · {failure.error}" for failure in failures)))
    atomic_file.write_locked_atomic(pending, f"{owner}\n{key}:alert\n{message}".encode(), mode=0o600)
    return True


def _send_image_alert(pending: Path) -> bool:
    """The caller holds the answer lock. Keep the same message and key until Send confirms delivery."""
    receipt = pending.with_suffix("")
    if not pending.exists():
        return True
    if receipt.read_bytes() != b"alerted":
        owner, key, message = pending.read_text().split("\n", 2)
        target, = change_page.review_alert_showrunners(staff.StaffId(owner))
        route = change_page.alert_recipient(target)
        result = change_page.send_to_staff(route.staff_id, SENDER, route.message(message), key=key, purpose="alert")
        if not isinstance(result, change_page.DeliveryConfirmed):
            return False
        atomic_file.write_locked_atomic(receipt, b"alerted", mode=0o600)
    pending.unlink()
    return True


def send_answer(root: Path, identity: str, answer: str, feedback: str, *, round_id: str | None = None,
                retry_key: str | None = None, draft: _AnswerDraft | None = None,
                shown_producer: staff.StaffId | ImageRecipientReading = ImageRecipientReading.CURRENT,
                shown_recipients: tuple[staff.StaffId, ...] | ImageRecipientReading = ImageRecipientReading.CURRENT,
                shown_receiver: str | ImageRecipientReading = ImageRecipientReading.CURRENT,
                owner_reference: image_store.ImageAnswers | None = None, check_only: bool = False,
                recovering: bool = False
                ) -> ImageAnswerSent:
    """Send to each recipient that has yet to confirm this answer."""
    if not image_store.IDENTITY.fullmatch(identity):
        raise question_record.AnswerRefused("not an image id")
    if answer == "feedback" and not feedback:
        raise question_record.AnswerRefused("enter feedback")
    directory = images_root(root)
    directory.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(directory / LOCK):
        try:
            key, saved = _picture_answer(directory, identity, answer, feedback, round_id, retry_key,
                                         shown_producer, shown_recipients, shown_receiver, owner_reference,
                                         check_only=check_only, draft=draft)
            if not saved["attempts"][key]["recipients"]:
                return ImageAnswerSent(pending=True)
        except OSError as error:
            raise AnswerNotSent(f"Could not save the picture answer: {error}. Try again.") from error
    with file_lock.exclusive(_answer_receipt(directory, identity, key).with_suffix(".lock"), wait=False) as claim:
        if claim is file_lock.LockResult.BUSY:
            return ImageAnswerSent(pending=True)
        return _deliver_answer(directory, identity, key, draft=draft, check_only=check_only, recovering=recovering)


def _deliver_answer(directory: Path, identity: str, key: str, *, draft: _AnswerDraft | None = None,
                    check_only: bool = False, recovering: bool = False) -> ImageAnswerSent:
    lock = directory / LOCK
    delivery_key = key.partition("/")[0]
    with file_lock.exclusive(lock):
        saved = image_store.read_answers(directory, identity)
        attempt = saved["attempts"][key]
        routes = _image_delivery_routes(directory, saved, attempt, delivery_key, recheck_waits=recovering or check_only)
    remaining = tuple(routes)
    failures: list[change_page.DeliveryFailure] = []
    pending: set[staff.StaffId] = set()
    outbound = ImageAnswerDelivery(attempt["message"], routes=routes, redirected=attempt.get("redirected", {}),
                                   prior_waits=attempt.get("waits", {}))
    if remaining:
        failures = change_page.send_once(SENDER, remaining, outbound, key=delivery_key, pending_recipients=pending)
    failed = {failure.recipient for failure in failures}
    with file_lock.exclusive(lock):
        current = image_store.read_answers(directory, identity)
        delivery = current["attempts"][key]
        previously_confirmed = set(delivery["confirmed"])
        attempted = {recipient for recipient in remaining if recipient in delivery["recipients"]
                     and _image_delivery_key(delivery_key, recipient, attempt)
                     == _image_delivery_key(delivery_key, recipient, delivery)}
        owner = staff.StaffId(current["owner"])
        queued = _queue_image_alert(directory, identity, key, owner,
                                    [failure for failure in failures if failure.recipient in outbound.final_failures])
        drop_owner = (len(delivery["recipients"]) > 1
                      and owner in attempted & outbound.final_failures
                      and owner not in previously_confirmed)
        if drop_owner:
            # The producer already has a route for this answer.
            delivery["recipients"].remove(owner)
            attempted.remove(owner)
        confirmed = sorted(previously_confirmed | (attempted - failed - pending))
        missing = set(delivery["recipients"]) - set(confirmed)
        waiting = bool(missing) and missing <= pending
        saved_waits = delivery.get("waits", {})
        waits: dict[str, send_result.HandoffWait] = {
            recipient: wait for recipient, wait in saved_waits.items()
            if recipient in delivery["recipients"]
            and (recipient not in attempted or recipient in pending or recipient in failed)}
        waits.update((recipient, wait) for recipient, wait in outbound.waits.items() if recipient in attempted)
        if drop_owner or delivery["confirmed"] != confirmed or delivery.get("pending", False) != waiting or waits != saved_waits:
            delivery["confirmed"] = confirmed
            if waits:
                delivery["waits"] = waits
            else:
                _ = delivery.pop("waits", None)
            if waiting:
                delivery["pending"] = True
            else:
                _ = delivery.pop("pending", None)
            image_store.write_answers(directory, current)
        notices = tuple((staff.StaffId(recipient), waits[recipient])
                        for recipient in delivery["recipients"] if recipient in waits)
        accepted = tuple(staff.StaffId(recipient) for recipient in delivery["recipients"] if recipient in confirmed)
        keep_picture = not missing and _close_answered_picture(directory, current, key)
    if queued:
        try:
            _ = _send_image_alert(_answer_receipt(directory, identity, key).with_suffix(".alert"))
        except (*change_page.SEND_ERRORS, ValueError) as error:
            print(f"review-links image answer alert {identity}: {error}", file=sys.stderr)
    if waiting:
        return ImageAnswerSent(pending=True, waits=notices, accepted=accepted)
    if not missing:
        return ImageAnswerSent(
            draft_confirmed=draft is not None and draft.matches(directory / identity, saved, delivery, delivery_key),
            keep_picture=keep_picture, waits=notices, accepted=accepted)
    members = staff.snapshot()
    reasons = [f"{_recipient_name(members, failure.recipient)} did not get the message ({failure.error})."
               for failure in failures if isinstance(failure.recipient, str) and failure.recipient in missing]
    raise SavedAnswerAwaitingDelivery(" ".join((*reasons, "Your answer is saved and waits. You do not need to do anything.")))


@dataclass(frozen=True)
class FeedbackRetry:
    due: float
    delay: float


def recover_answers(root: Path, retries: dict[tuple[str, str], FeedbackRetry],
                    maintenance: image_store.AnswerMaintenance | None = None, *,
                    stopping: Callable[[], bool] = lambda: False) -> bool:
    """Send saved feedback through the same delivery path as a form. Return False while work is left."""
    directory = images_root(root)
    if stopping():
        return False
    if not directory.is_dir():
        return True
    scan = (maintenance if maintenance is not None else image_store.AnswerMaintenance()).refresh(
        directory, stopping=stopping)
    if stopping():
        return False
    attempts = {(identity, key) for identity, keys in scan.retry_keys.items() for key in keys}
    alerts = {(path.name, "alert"): path for path in directory.glob(".review-link-image-receipt-*.alert")}
    attempts.update(alerts)
    for address in retries.keys() - attempts:
        if address[0] not in scan.saved_ids or address[0] in scan.retry_keys:
            del retries[address]
    for identity, key in sorted(attempts):
        if stopping():
            return False
        address = (identity, key)
        previous = retries.get(address)
        if previous is not None and monotonic() < previous.due:
            continue
        try:
            if address in alerts:
                pending = alerts[address]
                with file_lock.exclusive(pending.with_suffix(".lock"), wait=False) as claim:
                    done = claim is not file_lock.LockResult.BUSY and _send_image_alert(pending)
            else:
                result = send_answer(root, identity, "", "", retry_key=key, recovering=True)
                done = not result.pending and not result.waits
            if done:
                _ = retries.pop(address, None)
                continue
        except Exception as error:
            print(f"review-links image {identity}: {error}", file=sys.stderr)
        delay = (MOCKUPS_RECOVERY_INITIAL_SECONDS if previous is None
                 else min(MOCKUPS_RECOVERY_MAX_SECONDS, previous.delay * 2))
        retries[address] = FeedbackRetry(monotonic() + delay, delay)
    return scan.complete and not retries


# The group index is as wide as its cells need above 900px, so no name or time wraps.
# At 1108px and wider, the page fills the frame inside its 32px gutters, and the image
# column keeps its full 680px while the index is 300px or narrower. 1108 = 32 + 300 + 64 + 680 + 32.
# There a single card keeps 680px, and a pair card takes up to two of them: 1376 = 680 + 16 + 680.
# A pair stacks, before on top, when its card is narrower than 600px.
STYLE = "<style>" + page_frame.COUNTED_FOLD_STYLE + page_frame.ANSWER_HELP_STYLE + """[hidden]{display:none!important}
[data-images] article{padding:24px 0;border-top:1px solid #8886}[data-images] article:first-child{border-top:0;padding-top:8px}
[data-images] img{display:block;max-width:100%;height:auto;border:1px solid #8886;border-radius:6px}
[data-images] article{container-type:inline-size}
.image-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;align-items:start}
.image-pair figure{margin:0}.image-pair figcaption{margin:0 0 6px;font-weight:600}
@container (max-width:599px){.image-pair{grid-template-columns:minmax(0,1fr)}}
.image-title{margin:0 0 8px;font:inherit;white-space:pre-line;overflow-wrap:anywhere}
.image-title-with-brief{font-size:20px;line-height:1.3;font-weight:650}
.image-list-item{margin:0 0 11px;color:var(--ink-2);font-size:14px;overflow-wrap:anywhere}
.image-review-brief{display:grid;gap:5px;margin:0 0 14px;padding:10px 12px;border:1px solid var(--line);
border-radius:6px;background:var(--card);font-size:14px;line-height:1.4;overflow-wrap:anywhere}
.image-review-brief>div{display:grid;grid-template-columns:152px minmax(0,1fr);gap:8px}
.image-review-brief dt{font-weight:600}
.image-review-brief dd{margin:0;color:var(--ink-2);white-space:pre-line}
@container (max-width:525px){.image-review-brief>div{grid-template-columns:1fr;gap:0}}
.image-look-for{margin:0 0 12px;padding-inline-start:1.4em;color:var(--ink-2);font-size:.9rem}
.image-details{display:grid;grid-template-columns:max-content 1fr;column-gap:1ch;margin:0 0 12px;font:14px/1.45 ui-monospace,monospace;opacity:.8}
.image-details dt{white-space:pre}.image-details dd{margin:0}
[data-images] form{display:grid;gap:8px;margin-top:12px}
[data-images] textarea{font:inherit;width:100%;box-sizing:border-box;color:CanvasText;background:Canvas}
[data-saved-image-answer]+[data-saved-image-answer]{margin-top:12px}
[data-image-form] .review-actions button{margin:0}
[data-image-form] button:disabled{opacity:.45;cursor:default}
.page-question p,.image-answer-words,[data-image-answer-pending],#image-action-failure{white-space:pre-wrap;overflow-wrap:anywhere}
[data-images] .list-log-toggle{margin-top:4px}
[data-images] .list-log-fold>.page-question+.page-question{margin-top:36px;padding-top:28px;border-top:1px solid var(--line)}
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
.mockup-video{margin:0;padding:0;border:1px solid var(--line);border-radius:8px;overflow:hidden;
color:var(--ink);background:var(--surface-2,light-dark(var(--card),#1f1e1b))}
.mockup-video:popover-open{margin:auto;width:calc(100vw - 32px);max-height:100dvh}
.mockup-video::backdrop{background:#000c}
.mockup-video video{display:block;width:100%;background:#000;cursor:zoom-in}
.mockup-video:popover-open video{height:calc(100dvh - 98px);object-fit:contain;cursor:zoom-out}
.mockup-video p{margin:12px}
.video-bar{display:flex;align-items:center;gap:14px;padding:10px 14px;font-size:14px}
.video-bar button{display:grid;place-items:center;flex:none;width:44px;height:44px;margin:0;padding:0;
border:0;border-radius:8px;background:var(--accent);color:white;cursor:pointer}
.video-bar button[aria-label="Play"] g,.video-bar button[aria-label="Pause"] path{display:none}
.video-bar time{flex:none;font-variant-numeric:tabular-nums}
.video-bar time:last-child{color:var(--ink-2)}
.video-bar input{appearance:none;min-width:0;flex:1;margin:0;height:44px;cursor:pointer;
background:linear-gradient(90deg,var(--accent) var(--played,0%),light-dark(var(--line),#4a4943) 0) center/100% 6px no-repeat}
.video-bar input::-webkit-slider-thumb{appearance:none;width:18px;height:18px;border-radius:50%;background:white;box-shadow:0 0 2px #0006}
.video-bar input::-moz-range-thumb{width:18px;height:18px;border-radius:50%;background:white;border:0;box-shadow:0 0 2px #0006}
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

SCRIPT = (page_frame.DETAIL_END_SCRIPT + page_frame.REFRESH_SCRIPT + page_frame.CARD_SUBMIT_SCRIPT
          + page_frame.MOTION_SCRIPT + page_frame.ACTION_STATUS_SCRIPT + page_frame.PAGE_SAVE_SCRIPT + page_frame.COUNTED_FOLD_SCRIPT
          + pasted_image.WORDS_SCRIPT + page_frame.SENT_WORDS_SCRIPT) + r"""(() => {
const answerPending = """ + json.dumps(ANSWER_PENDING) + r""";
const waitWords = """ + json.dumps(dict(WAIT_WORDS)) + r""";
const empty = document.querySelector('[data-empty]');
const actionFailure = document.getElementById('image-action-failure');
let sendNotice = '', sendWaits = null;
function showImageResult(message, failed = false) {
  actionFailure.classList.toggle('action-failure', failed);
  showActionFailure(actionFailure, message);
}
const groups = document.querySelector('[data-image-groups]');
const layout = document.querySelector('[data-image-layout]');
const waiting = document.querySelector('[data-image-waiting]');
let list = document.querySelector('[data-images]');
const questionFolds = createCountedFolds(button => button.closest('[data-image]')?.dataset.image);
const motion = createCardMotion(() => list);
let refreshRequest = 0, readError = null;
const pendingAnswers = () => [...pictureStates.values()].filter(state => state.answer);
const refreshSeconds = () => list.dataset.refreshSeconds;
const imageLink = () => new URLSearchParams(location.hash.slice(1));
const linkedRequest = () => {
  const image = imageLink().get('image');
  return /^[0-9a-f]{12}$/.test(image ?? '') ? image : '';
};
const linkedImage = () => list.dataset.linkedImageRequest === linkedRequest()
  ? list.dataset.linkedImage || linkedRequest() : linkedRequest();
const linkedCard = () => document.getElementById('image-' + linkedImage());
const currentImageSnapshot = snapshotOrder();
// The server process that served the newest snapshot. A restart loses its record of finished sends.
let serverGeneration = pageRefreshFacts().generation;
function apply() {
  const image = linkedImage();
  layout.hidden = Boolean(image) && list.dataset.waitingImages.split(' ').includes(image);
  waiting.hidden = !layout.hidden;
  for (const card of list.querySelectorAll('[data-linked-picture]')) {
    const picture = card.querySelector('[data-linked-picture-details]');
    const selected = card.id === 'image-' + image;
    if (picture) picture.hidden = !selected;
    card.hidden = !selected && (!picture || !card.querySelector('[data-image-form], [data-saved-image-answer]'));
  }
  empty.hidden = Boolean(list.querySelector('article:not([hidden],[data-send-held])'));
  showGroups();
  empty.textContent = 'No images registered.';
}
// One row for each run of shown images from the same owner; the row opens the first image of the run.
function showGroups() {
  const rows = [];
  list.querySelectorAll('article[data-owner]:not([hidden],[data-send-held],[data-linked-picture])').forEach(card => {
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
const receiptStorageKey = 'images.last-answer:' + location.pathname;
let lastAnswerImage = '';
try { lastAnswerImage = sessionStorage.getItem(receiptStorageKey) || ''; } catch {}
function rememberAnswerImage(image) {
  lastAnswerImage = image;
  sendWaits = null;
  try { sessionStorage.setItem(receiptStorageKey, image); } catch {}
}
function showSavedWaits(root) {
  const waits = JSON.parse(root.dataset.answerWaits || '{}');
  const linked = root.dataset.linkedImage || root.dataset.linkedImageRequest;
  const saved = sendWaits ?? waits[lastAnswerImage || linked];
  showImageResult([saved, sendNotice].filter(Boolean).join('\n'));
}
function feedbackReceipt(result) {
  const waits = feedbackWaits(result);
  if (waits) return waits;
  if (result.state === 'pending') return result.reason || answerPending;
  if (result.state === 'done' && result.accepted?.length)
    return 'Sent to ' + result.accepted.join(' and ') + '.';
  if (result.state === 'done') return 'Saved.';
}
function feedbackWaits(result) {
  return (result?.waits || []).map(({recipient, wait}) => recipient + ' ' + waitWords[wait]).join('\n');
}
const pictureStates = new Map(), sentWords = [];
const forms = root => [...root.querySelectorAll('form[data-image-form]')];
const imageId = form => form.elements.image.value;
const formStatus = form => form.querySelector('[data-image-status]');
function pictureState(image) {
  if (!pictureStates.has(image)) {
    pictureStates.set(image, {draft: null, revision: 0, active: false, draftError: ''});
  }
  return pictureStates.get(image);
}
try {
  for (const [image, {words, token, round, questionRequest, retryAction, retryRound, title, ownerReference, error, requestId}] of
       JSON.parse(sessionStorage.getItem(draftStorageKey) || '[]')) {
    const draft = {words, token, round, questionRequest, retryAction, retryRound, title, ownerReference};
    if (requestId) {
      sentWords.push([image, {...draft, requestId}]);
      continue;
    }
    const state = pictureState(image);
    state.draft = draft;
    state.draftError = typeof error === 'string' ? error : '';
  }
} catch { /* The browser may block storage. */ }
function preventDraftLoss(event) {
  event.preventDefault();
  event.returnValue = true;
}
function keepDraft(draft) {
  return draft && (draft.words.trim() || draft.retryAction || draft.questionRequest);
}
function saveDrafts() {
  const drafts = [...sentWords];
  for (const [image, {draft, draftError}] of pictureStates) {
    if (keepDraft(draft)) drafts.push([image, {...draft, error: draftError}]);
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
  const changed = feedback.value !== (state.draft?.words ?? '');
  if (edited || changed) state.revision++;
  const title = state.draft?.title || form.closest('article').querySelector('h2')?.textContent;
  const savedRound = !changed && feedback.value ? state.draft?.round : undefined;
  state.draft = {...(changed ? null : state.draft), words: feedback.value, token: token.value,
    ownerReference: form.dataset.ownerReference || state.draft?.ownerReference, round: savedRound ?? round.value, title};
}
// SHA-256 over UTF-16LE works on the HTTP console as well as HTTPS.
const draftHashConstants = [
  0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
  0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
  0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
  0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
  0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
  0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
  0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
  0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2,
];
function draftWordsDigest(words) {
  const length = words.length * 2;
  const padded = new DataView(new ArrayBuffer(Math.ceil((length + 9) / 64) * 64));
  for (let i = 0; i < words.length; i++) padded.setUint16(i * 2, words.charCodeAt(i), true);
  padded.setUint8(length, 0x80);
  padded.setUint32(padded.byteLength - 8, Math.floor(length / 0x20000000));
  padded.setUint32(padded.byteLength - 4, length * 8);
  const hash = new Uint32Array([
    0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19,
  ]);
  const rotate = (word, count) => (word >>> count) | (word << (32 - count));
  const schedule = new Int32Array(64);
  for (let offset = 0; offset < padded.byteLength; offset += 64) {
    for (let i = 0; i < 16; i++) schedule[i] = padded.getInt32(offset + i * 4);
    for (let i = 16; i < 64; i++) {
      const left = schedule[i - 15], right = schedule[i - 2];
      const low = rotate(left, 7) ^ rotate(left, 18) ^ (left >>> 3);
      const high = rotate(right, 17) ^ rotate(right, 19) ^ (right >>> 10);
      schedule[i] = schedule[i - 16] + low + schedule[i - 7] + high;
    }
    let [a,b,c,d,e,f,g,h] = hash;
    for (let i = 0; i < 64; i++) {
      const upper = rotate(e, 6) ^ rotate(e, 11) ^ rotate(e, 25);
      const lower = rotate(a, 2) ^ rotate(a, 13) ^ rotate(a, 22);
      const next = h + upper + ((e & f) ^ (~e & g)) + draftHashConstants[i] + schedule[i];
      const other = lower + ((a & b) ^ (a & c) ^ (b & c));
      h = g; g = f; f = e; e = (d + next) | 0;
      d = c; c = b; b = a; a = (next + other) | 0;
    }
    const block = [a,b,c,d,e,f,g,h];
    for (let i = 0; i < hash.length; i++) hash[i] += block[i];
  }
  return Array.from(hash, word => word.toString(16).padStart(8, '0')).join('');
}
function restoreForms(root, previous = []) {
  const editable = new Map();
  const removed = new Map([...root.querySelectorAll('[data-removed-image]')].map(card => [card.dataset.removedImage, card]));
  const suppressed = new Set((root.dataset.suppressDrafts || '').split(' '));
  const confirmed = JSON.parse(root.dataset.confirmedDrafts || '{}');
  for (const form of forms(root)) {
    const image = imageId(form), state = pictureState(image);
    if (state.answer) {
      form.closest('article').remove();
      continue;
    }
    editable.set(image, form);
  }
  const previousEdits = new Map(previous.filter(form => !cardSubmitBlocked(form))
                                        .map(form => [imageId(form), form]));
  const answerConfirmed = ({words, token, retryAction, retryRound}) => {
    let digest;
    return confirmed[token]?.some(([action, round, sent]) => retryAction === action &&
      (retryRound ?? null) === round && (digest ??= draftWordsDigest(words.trim())) === sent);
  };
  let cleared = false;
  for (const entry of [...sentWords]) {
    if (!answerConfirmed(entry[1])) continue;
    sentWords.splice(sentWords.indexOf(entry), 1);
    cleared = true;
  }
  for (const [image, state] of pictureStates) {
    if (state.answer) continue;
    const previousForm = previousEdits.get(image);
    const unresolved = previousForm && document.hasUnresolvedImagePaste?.(previousForm.elements.feedback);
    if (state.draft && !unresolved && answerConfirmed(state.draft)) {
      state.draft = null;
      state.draftError = '';
      cleared = true;
    }
    const draft = state.draft;
    let form = editable.get(image);
    if (!form && draft && (keepDraft(draft) || unresolved)) {
      const template = document.querySelector('[data-image-draft-template]').content;
      const savedCard = removed.get(image);
      if (suppressed.has(draft.token)) continue;
      const linkedControls = root.dataset.linkedImage === image &&
        root.querySelector('[data-linked-picture] :is([data-image-sequence], .video-slot)');
      const original = linkedControls || savedCard || previousForm?.closest('[data-image-draft]') ? template.firstElementChild
        : previousForm?.closest('article') ?? template.firstElementChild;
      const card = original.cloneNode(true);
      card.id = 'image-draft-' + image;
      if (original === template.firstElementChild) card.querySelector('h2').textContent = draft.title || 'Picture ' + image;
      if (original === template.firstElementChild && previousForm) card.querySelector('form').replaceWith(previousForm.cloneNode(true));
      form = card.querySelector('form');
      form.elements.image.value = image;
      form.elements.token.value = draft.token;
      form.dataset.ownerReference = draft.ownerReference ?? '';
      form.elements.feedback_round.value = draft.round;
      form.elements.feedback.id = 'feedback-' + image;
      form.querySelector('label').htmlFor = form.elements.feedback.id;
      if (savedCard) {
        const edit = document.createElement('div');
        edit.id = card.id;
        edit.dataset.imageDraft = '';
        edit.append(form);
        savedCard.append(edit);
      } else {
        root.append(card);
      }
    }
    if (form) {
      if (draft) form.elements.feedback.value = draft.words;
      showActionFailure(formStatus(form), state.draftError);
    } else {
      pictureStates.delete(image);
    }
  }
  if (cleared) saveDrafts();
}
function setPictureSubmitting(image, submitting) {
  for (const form of forms(list)) {
    if (imageId(form) !== image) continue;
    setCardSubmitting(form, submitting);
    if (!submitting) syncAnswerRoutes(form, pictureState(image).draft);
  }
}
function clearDraft(state, form) {
  state.draft = null;
  state.draftError = '';
  if (form) form.elements.feedback.value = '';
  saveDrafts();
}
function returnDraft(image, sent, message) {
  const state = pictureState(image), latest = state.draft?.words ? state.draft : null;
  const {words, token, round, title, ownerReference, questionRequest} = sent;
  state.draft = latest ? {...latest, words: appendWords(latest.words, words), questionRequest: undefined}
    : {words, token, round, title, ownerReference, questionRequest};
  state.draftError = message;
  state.revision++;
  const form = forms(list).find(form => imageId(form) === image);
  if (!form) return void pageRefresh.refresh(true);
  form.elements.feedback.value = state.draft.words;
  syncAnswerRoutes(form, state.draft);
  showActionFailure(formStatus(form), message);
}
function syncAnswerRoutes(form, draft) {
  const words = form.elements.feedback.value.trim();
  for (const button of form.querySelectorAll('button[value="feedback"],button[value="question"]'))
    button.disabled = Boolean(form.dataset.sending) || !words;
  const [current, ...saved] = form.querySelectorAll('[data-image-answer-route]');
  if (!current) return;
  let digest;
  for (const button of form.querySelectorAll('button[value="feedback"],button[value="approved"]')) {
    const round = (draft?.retryAction === button.value ? draft.retryRound : undefined)
      ?? form.elements.feedback_round.value;
    const route = saved.find(({dataset}) => dataset.answerAction === button.value &&
      dataset.answerRound === round && dataset.answerDigest === (digest ??= draftWordsDigest(words))) ?? current;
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
function videoLength(video) {
  if (Number.isFinite(video.duration)) return video.duration;
  const ranges = video.seekable;
  return ranges.length ? ranges.end(ranges.length - 1) : 0;
}
function reloadVideo(video) {
  const time = video.currentTime;
  video.load();
  video.currentTime = time;
}
function stopVideo(video) {
  video.starting = false;
  video.pause();
}
function videoStatus(video) {
  return fetch(video.src, {headers: {Range: 'bytes=0-0'}, cache: 'no-store', signal: pageRequestSignal()})
    .then(reply => reply.status, () => 0);
}
const videoSent = status => status === 200 || status === 206;
function showVideo(video, shown) {
  const player = video.parentElement;
  video.hidden = player.querySelector('.video-bar').hidden = !shown;
  player.querySelector('p').hidden = shown;
}
// The text stays until the server sends the file.
async function showReturnedVideo(video) {
  if (!videoSent(await videoStatus(video)) || !video.missing || !video.isConnected) return;
  video.missing = false;
  video.reloadedAt = undefined;
  showVideo(video, true);
  video.load();
}
async function videoFailed(video) {
  const {error} = video;
  let missing = false;
  if (error.code !== MediaError.MEDIA_ERR_DECODE) {
    // Code 4 is an unknown format or a failed request. The status and a second load show which one.
    const status = error.code !== MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED ? 0 : await videoStatus(video);
    if (video.error !== error || !video.isConnected) return;
    const sent = videoSent(status);
    missing = status === 404 || status === 416;
    if (!sent && !missing) return stopVideo(video);
    if (sent && video.reloadedAt === undefined) {
      const playing = video.starting || !video.paused;
      video.reloadedAt = video.currentTime;
      reloadVideo(video);
      if (playing) video.play().catch(() => {});
      return;
    }
  }
  stopVideo(video);
  video.missing = missing;
  showVideo(video, false);
}
function bindVideo(player) {
  const video = player.querySelector('video'), button = player.querySelector('button');
  const bar = player.querySelector('input'), [position, length] = player.querySelectorAll('time');
  const clock = seconds => Math.floor(seconds / 60) + ':' + String(Math.floor(seconds % 60)).padStart(2, '0');
  let frame;
  function update() {
    const duration = videoLength(video);
    const playing = !video.paused && !video.ended;
    const action = playing ? 'Pause' : 'Play';
    if (button.getAttribute('aria-label') !== action) button.setAttribute('aria-label', action);
    if (Number(bar.max) !== duration) {
      length.textContent = clock(duration);
      bar.max = duration;
    }
    const now = clock(video.currentTime);
    if (position.textContent !== now) position.textContent = now;
    if (bar.getAttribute('aria-valuetext') !== now) bar.setAttribute('aria-valuetext', now);
    bar.value = video.currentTime;
    bar.style.setProperty('--played', (duration ? 100 * video.currentTime / duration : 0) + '%');
    cancelAnimationFrame(frame);
    if (playing && video.isConnected) frame = requestAnimationFrame(update);
  }
  for (const event of ['durationchange','progress','loadeddata','play','pause','ended','seeked','timeupdate']) {
    video.addEventListener(event, update);
  }
  // One automatic reload is permitted until the video plays past that place or the user presses Play.
  video.addEventListener('timeupdate', () => {
    if (!video.paused && video.currentTime > video.reloadedAt) video.reloadedAt = undefined;
  });
  video.addEventListener('playing', () => { video.starting = false; });
  video.addEventListener('error', () => videoFailed(video));
  if (video.error) videoFailed(video);
  update();
  button.onclick = () => {
    if (!video.paused) return stopVideo(video);
    if (video.ended) video.currentTime = 0;
    video.reloadedAt = undefined;
    // A failed load pauses the video. This keeps the Play press until the video plays or stops.
    video.starting = true;
    if (video.error) reloadVideo(video);
    // The error event reports a failed load.
    video.play().catch(() => {});
  };
  bar.oninput = () => { if (video.readyState) video.currentTime = bar.valueAsNumber; };
  video.onclick = () => {
    if (!player.showPopover) return;
    if (player.hasAttribute('popover')) return player.hidePopover();
    player.parentElement.style.height = player.offsetHeight + 'px';
    player.popover = 'auto';
    player.showPopover();
    video.setAttribute('aria-label', 'Close large video');
  };
  video.onkeydown = event => {
    if (event.key !== 'Enter' && event.key !== ' ') return;
    event.preventDefault();
    video.click();
  };
  player.ontoggle = event => {
    if (event.newState !== 'closed') return;
    player.removeAttribute('popover');
    player.parentElement.style.height = '';
    video.setAttribute('aria-label', 'Enlarge video');
  };
}
// Both lists must stay connected during moveBefore. A file URL includes the picture id.
// A player with a failed first load gives its place to the new player, which loads the file again.
function replaceImages(fresh) {
  const players = new Map();
  for (const video of list.querySelectorAll('.video-slot video')) {
    const empty = !video.starting && video.error && !video.readyState && !video.currentTime;
    if (video.hidden || !empty) players.set(video.src, video);
  }
  const moves = [];
  for (const slot of fresh.querySelectorAll('.video-slot')) {
    const video = players.get(slot.querySelector('video').src);
    if (!video) continue;
    players.delete(video.src);
    const mark = document.createComment('video');
    slot.replaceWith(mark);
    moves.push([mark, video, slot]);
  }
  list.before(fresh);
  for (const [mark, video, slot] of moves) {
    const player = video.parentElement, kept = player.parentElement;
    try {
      if (mark.parentElement.moveBefore) {
        mark.parentElement.moveBefore(kept, mark);
      } else {
        const time = video.currentTime, playing = !video.paused, large = player.hasAttribute('popover');
        mark.before(kept);
        if (time) video.currentTime = time;
        if (playing) video.play().catch(() => {});
        if (large) player.showPopover?.();
      }
    } catch {
      // Use the new player if the browser cannot restore the old one.
      kept.remove();
      mark.before(slot);
    }
    mark.remove();
    if (video.missing) showReturnedVideo(video);
  }
  list.remove();
}
function bind(root) {
  for (const player of root.querySelectorAll('.mockup-video')) {
    if (!player.ontoggle) bindVideo(player);
  }
  showSequences(root);
  document.restorePastedImagePreviews?.(root);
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
  const action = event.submitter?.value, question = action === 'question';
  readEdit(form, state);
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
  if (question) {
    draft.questionRequest ??= Array.from(crypto.getRandomValues(new Uint8Array(16)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    body.set('question_request', draft.questionRequest);
    if (form.dataset.questionRound) body.set('feedback_round', form.dataset.questionRound);
  } else {
    if (draft.ownerReference) body.set('owner_reference', draft.ownerReference);
    body.set('feedback_round', draft.retryAction === action ? draft.retryRound ?? draft.round : draft.round);
    draft.retryAction = action;
    draft.retryRound = body.get('feedback_round') ?? undefined;
  }
  state.draftError = '';
  const revision = state.revision;
  state.active = true;
  ++refreshRequest;
  setPictureSubmitting(image, true);
  const field = form.elements.feedback;
  if (field) field.readOnly = true;
  showActionFailure(status);
  sendNotice = '';
  if (!question && lastAnswerImage !== image) {
    rememberAnswerImage(image);
  }
  showSavedWaits(list);
  saveDrafts();
  const card = form.closest('article'), saveWait = form.querySelector('[data-save-wait]');
  const hold = holdCard(card, hidden => {
    const video = card.querySelector('video');
    if (hidden && video) stopVideo(video);
    apply();
  }, {undoPressed: () => showActionFailure(saveWait)});
  const submitted = form.closest('[data-image-draft]');
  // A saved answer or a linked picture stays; only the sent draft leaves it.
  const staying = !question && submitted && (card.hasAttribute('data-linked-picture') ||
    card.querySelectorAll('[data-saved-image-answer], [data-image-draft]').length > 1);
  const draftOnly = staying && submitted !== card;
  // The item leaves at the press and the save runs after it (docs/console_pages.md).
  const showSent = () => submitted?.removeAttribute('data-send-held');
  const onStored = stored => {
    if (!stored) return;
    if (draftOnly) {
      submitted.setAttribute('data-send-held', '');
      apply();
    } else hold.hide();
  };
  let postFailed = false, retryable = true, checkingSend = true;
  let answerId;
  try {
    const response = await hold.post(location.pathname, {
      method: 'POST', body, requestTimeoutSeconds: pageRequestSeconds(), onStored, closedStatus: saveWait,
      itemName: draft.title || card.querySelector('h2')?.textContent.trim() || image,
      buttonName: (event.submitter?.querySelector('span') ?? event.submitter)?.textContent.trim() || action || 'Delete',
      onRequestId: id => {
        if (!question) answerId = id;
        draft.requestId = id;
        saveDrafts();
      },
      filedReceipt: question ? undefined : feedbackReceipt,
    }, question ? sendReceiver(event.submitter) : undefined);
    checkingSend = false;
    const result = question && response.ok ? {} : await response.json().catch(() => null);
    const saved = !question && (result?.saved === true || response.ok && result?.state === 'pending');
    if (!response.ok && !saved) {
      retryable = response.status >= 500;
      const reason = result?.reason, unproved = reason === """ + json.dumps(page_frame.UNCONFIRMED_SAVE) + r""";
      checkingSend = !unproved && (response.status === 503 && result?.code !== 'console_down' || response.headers.get('X-Send-Hold-Outcome') === 'missing');
      throw response.status < 500 || unproved ? new PageSaveRefusal(reason || 'HTTP ' + response.status)
        : new Error(reason || 'HTTP ' + response.status);
    }
    const completed = question || saved || (response.status === 200 && result?.state === 'done');
    if (!question && image === lastAnswerImage && completed) {
      sendWaits = feedbackWaits(result) || null;
    }
    sendNotice = completed ? '' : result?.reason || answerPending;
    showSavedWaits(list);
    if (form.elements.feedback.value !== (state.draft?.words ?? '')) {
      readEdit(form, state);
      saveDrafts();
    }
    if (!completed) throw new PageSaveRefusal(""" + json.dumps(page_frame.UNCONFIRMED_SAVE) + r""");
    noteSaveSuccess('Images');
    const draftConfirmed = state.revision === revision;
    if (draftConfirmed) clearDraft(state, form);
    if (question) {
      card.remove();
      list.dataset.waitingImages += ' ' + card.dataset.image;
      apply();
    } else {
      if (result.keep_picture) {
        showSent();
        hold.restore();
      } else if (staying) {
        if (draftConfirmed) submitted.remove();
        else showSent();
        hold.restore();
        apply();
      } else if (card.hasAttribute('data-send-held')) {
        card.remove();
        apply();
      } else await motion.removeCard(card, apply);
    }
  } catch (error) {
    postFailed = true;
    const undone = error instanceof SendUndone;
    checkingSend = checkingSend && !undone && Boolean(answerId);
    if (checkingSend) {
      state.answer = answerId;
      state.answerGeneration = serverGeneration;
      hold.hide();
    } else {
      delete state.draft?.requestId;
      showSent();
      hold.restore();
    }
    const message = undone || checkingSend ? error.message : pageSaveLine(error);
    state.draftError = message;
    if (!checkingSend && (!retryable || undone) && !question && state.revision === revision) {
      state.draft.retryAction = undone ? retryAction : undefined;
      state.draft.retryRound = undone ? retryRound : undefined;
    }
    saveDrafts();
    if (undone || checkingSend) showActionFailure(status, message);
    else void showSaveFailure(status, 'Images', error).then(shown => {
      // A refresh can draw the card again, so the saved draft error keeps the full line.
      if (shown === message || state.draftError !== message) return;
      state.draftError = shown;
      saveDrafts();
      if (form.isConnected) showActionFailure(formStatus(form), shown);
    });
    apply();
    if (undone) field?.focus();
  } finally {
    state.active = false;
    if (!checkingSend) {
      setPictureSubmitting(image, false);
      if (field) field.readOnly = false;
    }
    pageRefresh.changed();
    if (question && !postFailed) void pageRefresh.refresh(true);
    else void refresh().catch(error => {
      if (!postFailed || checkingSend) showImageResult('Update failed: ' + error.message, true);
    });
  }
}
const sending = () => [...pictureStates.values()].some(state => state.active);
// The read after a send does not go through pageRefresh, so it waits for the feedback pane by itself.
async function refresh(_supersede=false,current=()=>true,pauseForTyping=pageTypingPause(0)) {
  const own = ++refreshRequest;
  const linked = linkedRequest();
  const isCurrent = () => own === refreshRequest && current() && linked === linkedRequest();
  try {
    const query = new URLSearchParams();
    if (linked) query.set('image', linked);
    for (const state of pendingAnswers()) query.append('after-answer', state.answer + '@' + state.answerGeneration);
    const url = location.pathname + (query.size ? '?' + query : '');
    const response = await fetch(url, {cache: 'no-store', signal: pageRequestSignal()});
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const markup = await readCompleteDetail(response, 'The page has no image list.');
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
    const newer = reloadForNewScript(page, () => sending() || document.hasUnresolvedImagePaste?.() || !saveDrafts());
    if (newer) return newer;
    const facts = pageRefreshFacts(page);
    if (!currentImageSnapshot(facts) || sending()) return;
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
    const pendingHere = root => [...root.querySelectorAll('[data-image-answer-pending]')].some(
      status => status.dataset.imageAnswerPending === lastAnswerImage);
    restoreForms(fresh, previous);
    if (sendNotice === answerPending && pendingHere(list) && !pendingHere(fresh)) sendNotice = '';
    sendWaits = null;
    showSavedWaits(fresh);
    questionFolds.restore(fresh);
    const top = scrollY;
    const wasWaiting = !waiting.hidden;
    const previousTarget = linkedScrollTarget()?.id;
    const restoreFocus = restoreFocusAfterRefresh();
    motion.finish();
    replaceImages(fresh);
    list = fresh;
    bind(list);
    apply();
    restoreFocus();
    if (previousRate !== refreshSeconds()) pageRefresh.restart();
    scrollTo({top, behavior: 'instant'});
    if (previousTarget !== linkedScrollTarget()?.id || (wasWaiting && waiting.hidden)) scrollToLinkedImage();
    return facts;
  } catch (error) {
    if (isCurrent() && !sending()) {
      readError = error;
      throw error;
    }
  }
}
function selectImage(target) {
  void motion.scrollCard(target);
}
function linkedScrollTarget() {
  const card = linkedCard();
  const request = linkedRequest();
  if (card || !request || list.dataset.linkedImageRequest !== request || list.dataset.linkedImage) return card;
  return document.getElementById('image-draft-' + request);
}
function scrollToLinkedImage(animate = false) {
  const target = linkedScrollTarget();
  if (target && animate) selectImage(target);
  else if (target) motion.scroll(target, true);
}
function openLinkedImage(animate = false) {
  if (linkedRequest() && !linkedCard() && waiting.hidden && list.dataset.linkedImageRequest !== linkedRequest()) {
    void pageRefresh.refresh(true);
  } else {
    scrollToLinkedImage(animate);
  }
}
addEventListener('hashchange', () => {
  apply();
  openLinkedImage(true);
});
const pageRefresh = createPageRefresh(refresh, refreshSeconds);
document.addEventListener('click', event => {
  if (questionFolds.handleClick(event)) return;
  if (!event.target.matches('[data-retry-image-read]')) return;
  // Retry changes at the press. A failed read enables it again and shows the failure.
  const retry = event.target;
  retry.disabled = true;
  readError = null;
  void pageRefresh.refresh(true).then(() => {
    if (!retry.isConnected) return;
    retry.disabled = false;
    if (readError) showImageResult('Update failed: ' + readError.message, true);
  });
});
showSavedWaits(list);
restoreForms(list);
bind(list);
// An image link opens its image at once.
apply();
openLinkedImage();
followSentWords(sentWords, ([image, sent], message) => {
  if (message === null) void pageRefresh.refresh(true);
  else returnDraft(image, sent, message);
  saveDrafts();
});
})();"""
VERSION_PARTS = (change_page.DOCUMENT_ASSETS, STYLE, SCRIPT)
SCRIPT_VERSION = page_version.script_version(*VERSION_PARTS)


@dataclass(frozen=True)
class UnclaimedChangeImages:
    days: float
    total: int
    folders: tuple[Path, ...]


def _commit_images(names: re.Pattern[str]) -> Iterable[str]:
    from scripts.worktree import worktree_records

    words = (*worktree_records.built_repository_words(), *worktree_records.main_checkout_words())
    seen: set[Path] = set()
    for word in dict.fromkeys(words):
        try:
            repo = worktree_records.main_checkout_for_word(word)
            if repo in seen:
                continue
            seen.add(repo)
            shallow = change_review.git_step("-C", str(repo), "rev-parse", "--is-shallow-repository")
            if shallow.returncode:
                raise ValueError(f"{repo}: {shallow.stderr.strip() or 'git rev-parse failed'}")
            if shallow.stdout.strip() != "false":
                raise ValueError(f"{repo}: repository is shallow")
            # Old messages can contain invalid UTF-8. Picture names use only ASCII.
            log = subprocess.run(["git", "-C", str(repo), "--no-replace-objects", "log",
                                  "--all", "--encoding=UTF-8", "--format=%B"],
                                 capture_output=True, encoding="utf-8", errors="replace", check=False,
                                 timeout=change_review.git_step_timeout())
            if log.returncode:
                raise ValueError(f"{repo}: {log.stderr.strip() or 'git log failed'}")
        except (OSError, ValueError, worktree_records.Refused, subprocess.TimeoutExpired, change_review.ChangeReviewError) as error:
            raise ValueError(f"{word}: {error}") from error
        yield from names.findall(log.stdout)


def unclaimed_change_images(root: Path, now: float, *, folder_names: tuple[str, ...] = ()) -> UnclaimedChangeImages:
    """List old pictures that no source names. An empty selection checks all folders."""
    directory = root.absolute() / image_store.CHANGE_FOLDER
    if not stat.S_ISDIR(directory.lstat().st_mode):
        raise ValueError(f"{directory} must be a folder and cannot be a symlink.")
    days = conf.read("review_links").number("change_image_unclaimed_days")
    total = 0
    candidates: set[str] = set()
    for folder in directory.iterdir():
        if folder_names and folder.name not in folder_names:
            continue
        if not image_store.IDENTITY.fullmatch(folder.name):
            continue
        try:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode):
                continue
            if info.st_mtime < now - days * 86400:
                _ = os.listdir(folder)
                candidates.add(folder.name)
            total += 1
        except FileNotFoundError:
            continue

    # Picture names can overlap in a longer string of hexadecimal digits.
    names = re.compile(f"(?=({image_store.IDENTITY.pattern}))")
    # A row can move from a commit or plan to an item during the scan, never back.
    candidates.difference_update(_commit_images(names))
    try:
        plans = list((root / ".change-publication").iterdir())
    except FileNotFoundError:
        plans = []
    for plan in plans:
        try:
            candidates.difference_update(names.findall(plan.read_text(encoding="utf-8")))
        except FileNotFoundError:
            continue
        except UnicodeError as error:
            raise ValueError(f"{plan}: {error}") from error

    # The scanner checks for a stop at each item file before it filters by name.
    has_items = False

    def note_item_file() -> bool:
        nonlocal has_items
        has_items = True
        return False

    items = list_records.scan_list_records(require_root=True, naming=folder_names, stopping=note_item_file)
    if not has_items:
        raise ValueError("The List has no items.")
    for record in items:
        path = list_records.item_store(record.keeper).path(record.item.id)
        candidates.difference_update(names.findall(path.read_text(encoding="utf-8")))

    # The saved text of each item covers the changes on items. Read only the tables here.
    reviews = change_review.lists_directory()
    lists = {change_review.review_list_source(path) for path in reviews.iterdir()
             if path.match(change_review.PREFIX + "*.md")}
    if not lists:
        raise ValueError(f"{reviews} has no review lists.")
    here = local_machine()
    for member in staff.snapshot().find(kind="showrunner"):
        doc = member.doc
        if not isinstance(doc, (staff.LiveDoc, staff.WrappedDoc)) or not staff.same_worktree_host(doc.machine, here):
            continue
        try:
            named = change_review.named_review_list(doc.path)
        except UnicodeError as error:
            raise ValueError(f"{doc.path}: {error}") from error
        if isinstance(named, change_review.NoPublicationList):
            continue
        path = change_review.review_list_source(named)
        # A document can name a list that has no row yet. Its folder must be there.
        if path.exists() or not path.parent.is_dir():
            lists.add(path)
    for path in sorted(lists):
        snapshot = change_review.source_snapshot(path)
        # A missing source gives an empty template to callers that create review lists.
        _ = path.stat()
        for row in (*snapshot.pending, *snapshot.reviewed):
            candidates.discard(row.get(change_review.IMAGE, ""))
    return UnclaimedChangeImages(days, total, tuple(directory / name for name in sorted(candidates)))


UNCLAIMED_HELP = (
    "This command only reads. A save can name a picture after the first read. "
    "Before removal, read the names a second time under change_review.image_reference_lock. "
    "Keep the lock and remove only pictures that still have no name."
)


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
    _ = add.add_argument("--title", required=True, help="the action and its result on one line")
    _ = add.add_argument("--purpose", default="", help="answer to What is this for?")
    _ = add.add_argument("--changes", default="", help="answer to What changes?")
    _ = add.add_argument("--decision", default="", help="answer to What do you decide?")
    _ = add.add_argument("--look-for", action="append", default=[], help="one point to check; repeat for each point")
    _ = add.add_argument("--owner", required=True, help="the staff id that owns the image")
    subject = add.add_mutually_exclusive_group(required=True)
    _ = subject.add_argument("--change", help="the change id, such as <list>/C12")
    _ = subject.add_argument("--phase", help="the phase id")
    _ = add.add_argument("--list-item", help="the List item, such as L324")
    _ = add.add_argument("--design-run", help="the run that made the design for --list-item")
    remove = actions.add_parser("delete", help="remove an image from Mockups and keep its files")
    _ = remove.add_argument("--id", required=True, help="the image id")
    _ = actions.add_parser("unclaimed", help=UNCLAIMED_HELP, description=UNCLAIMED_HELP)
    clean = actions.add_parser("clean-links", help="find links to deleted pictures in the List")
    _ = clean.add_argument("--write", action="store_true", help="update the links")
    reply = actions.add_parser('answer', help='answer a question and return the image to the user')
    _ = reply.add_argument('--id', required=True, help='the image id')
    _ = reply.add_argument('--question', required=True, help='the question id, such as Q1')
    _ = reply.add_argument('--text', required=True, help='the answer for the user')
    _ = reply.add_argument(new_item_answer.NEW_ITEM_OPTION, default='', help=new_item_answer.NEW_ITEM_HELP)
    args = parser.parse_args(arguments)
    if cast(str, args.action) == "unclaimed":
        try:
            report = unclaimed_change_images(review_link.review_root().resolve(), time.time())
        except (OSError, ValueError, change_review.ChangeReviewError) as error:
            print(f"images: {' '.join(str(error).splitlines())}", file=sys.stderr)
            return 1
        print(f"{len(report.folders)} of {report.total} picture folders have no name and are older than {report.days:g} days")
        for folder in report.folders:
            print(folder)
        return 0
    return _run_admitted(args, parser)


@admitted
def _run_admitted(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    try:
        if cast(str, args.action) == "register":
            design_run = cast(str | None, args.design_run)
            item_id = cast(str | None, args.list_item)
            if design_run is not None:
                if not item_id:
                    parser.error("--design-run requires --list-item")
                list_records.validate_one_line(design_run, "design run")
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
                              list_item=item_id, two_halves=cast(bool, args.two_halves),
                              sequence=sequence, review_brief={"purpose": cast(str, args.purpose),
                                                               "changes": cast(str, args.changes),
                                                               "decision": cast(str, args.decision)})
            replace_copies = True
            origin = f"http://{review_link.link_host()}:{conf.read('review_links').whole('server_port')}"
            print(f"registered {record['id']}: "
                  + " ".join(f"{origin}{image_path(record, file)}" for _, file in shown_files(record)))
            print(f"Image link: {picture_links.console_link(origin, record['id'])}", flush=True)
            if item_id:
                from scripts.direct import item_steps

                item_steps.design(item_id, record["id"], record["owner"])
            if design_run is not None and item_id:
                keeper = linked_image_keeper(record, item_id)
                try:
                    replace_copies = the_list.finish_design(keeper, item_id, design_run)
                except (*review_link.SNAPSHOT_ERRORS, staff.StaffRefused) as error:
                    print(f"images: The picture is saved. Cannot update the design for {item_id}. {error}", file=sys.stderr)
                    print("Retry with ~/.claude/scripts/lib/py ~/.claude/scripts/production/the_list.py "
                          + f"design-ready --id {item_id} --run {shlex.quote(design_run)} --keeper {shlex.quote(keeper)}",
                          file=sys.stderr)
                    return 1
            if replace_copies:
                for older in replace_older_copies(review_link.review_root().resolve(), record):
                    print(f"replaced {older}: the same owner, List item and title")
        elif cast(str, args.action) == 'answer':
            root = review_link.review_root().resolve()
            identity = cast(str, args.id)
            picture = image_store.read_record(ImageReplyStore(images_root(root)).folder(identity))
            answer_question(root, identity, cast(str, args.question),
                            new_item_answer.checked_text(cast(str, args.text), cast(str, args.new_item)))
            print(f"answered {picture.get('list_item', picture['title'])}")
        elif cast(str, args.action) == "clean-links":
            result = _clean_links(review_link.review_root().resolve(), write=cast(bool, args.write))
            count = sum(len(row.deleted_pictures) for row in result.changes)
            pictures = {identity for row in result.changes for identity in row.deleted_pictures}
            print(f"{_count_word(count, 'link')} to {_count_word(len(pictures), 'deleted picture')}"
                  + f" in {_count_word(len(result.changes), 'item')}")
            for row in result.changes:
                print(f"{row.item} ({row.keeper}): {_count_word(len(row.deleted_pictures), 'link')}")
            for failure in result.failures:
                print(f"images: {failure.message()}", file=sys.stderr)
            return int(bool(result.failures))
        else:
            delete(review_link.review_root().resolve(), cast(str, args.id))
            print(f"deleted {cast(str, args.id)}")
    except (*review_link.SNAPSHOT_ERRORS, staff.StaffRefused) as error:
        print(f"images: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(staff.record_command(__file__, sys.argv[1:], main))
