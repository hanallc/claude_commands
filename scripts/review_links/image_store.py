"""Store console images, image questions and temporary change images."""
from __future__ import annotations

import html
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from scripts.lib import atomic_file, file_lock
from scripts.lib.process_group import run_process_group
from scripts.message.send_result import HandoffWait
from scripts.production import change_routing, delivery_state
from scripts.review_links import question_record, review_keys

CHANGE_FOLDER = "change-images"
IMAGES_FOLDER = "images"
RECORD = ".review-link-image.json"
REMOVED = "removed_from_mockups"
DRAFT_PREFIX = ".review-link-draft-"
SUFFIXES = frozenset((".png", ".jpg", ".jpeg", ".gif", ".webp"))
VIDEO_SUFFIXES = frozenset((".mp4", ".webm"))
VIDEO_RULE = "Use a video only as a single Mockups file with --image."
IDENTITY = re.compile(r"[0-9a-f]{12}")
_ANSWERS_PREFIX = ".review-link-image-answers-"
_PAGE_ANSWERS_PREFIX = ".review-link-image-page-answers-"
_LEGACY_REPLACEMENT_PREFIX = ".review-link-image-replacement-"
# The first field of a new answer carries its size and replacement.
_REPLACEMENT_HEADER = re.compile(rb'\{"_picture_revision":"([0-9a-f]{16}):([0-9a-f]{12}|------------)",')
_REPLACEMENT_HEADER_SIZE = len(b'{"_picture_revision":"0000000000000000:------------",')
# The page index stores JSON metadata before the display text.
_FEEDBACK_HEADER = re.compile(rb"M2 ([0-9a-f]{16}) ([0-9a-f]{64})\n")
_FEEDBACK_HEADER_SIZE = len(b"M2 ") + 16 + 1 + 64 + 1
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_LIST_ITEM_ID = re.compile(r"L[1-9][0-9]*")
LOCK = ".review-link-images.lock"
# The first line of a Mockups page answer message is this prefix and then the answer.
ANSWER_PREFIX = "From the user (via the Mockups page): "
APPROVED_ANSWER = "your image is approved."
ANSWERS = {"approved": APPROVED_ANSWER, "feedback": "your image is not approved. The feedback follows."}
# Chrome clips a headless screenshot below about 150 pixels.
MIN_OUTPUT_IMAGE_HEIGHT = 160


class ImageReference(TypedDict):
    id: str
    owner: str
    registered_at: str
    list_item: NotRequired[str]
    list_keeper: NotRequired[str]


class ImageHeading(TypedDict):
    title: str
    look_for: list[str]


class ImageReviewBrief(TypedDict, total=False):
    purpose: str
    changes: str
    decision: str


class SequenceImage(TypedDict):
    file: str
    name: str


class ImageRecord(ImageReference, ImageHeading):
    file: str
    subject: str
    review_brief: NotRequired[ImageReviewBrief]
    # A pair keeps its second image in file and its first image here.
    before: NotRequired[str]
    # A sequence keeps each image and its name in order; file names the first image for older services.
    sequence: NotRequired[list[SequenceImage]]
    # Set after all recipients accept the answer.
    feedback_at: NotRequired[str]
    questions: NotRequired[list[question_record.StoredQuestion]]
    question_pictures: NotRequired[dict[str, dict[str, str]]]


class AnswerDeliveryProgress(TypedDict):
    answered: list[str]
    recipients: list[str]
    confirmed: list[str]
    owner_feedback: NotRequired[bool]
    waits: NotRequired[dict[str, HandoffWait]]


class ImageAnswer(AnswerDeliveryProgress):
    message: str
    # The recipients that got the message before the picture line joined it.
    picture_recipients: NotRequired[dict[str, list[str]]]
    words: NotRequired[str]
    pending: NotRequired[bool]
    redirected: NotRequired[dict[str, str]]


class ImageFeedbackReference(ImageReference):
    heading: NotRequired[ImageHeading]


class ImageAnswerHistory(ImageFeedbackReference):
    # A newer registration of the same picture removed this copy.
    replaced_by: NotRequired[str]


class ImageAnswers(ImageAnswerHistory):
    attempts: dict[str, ImageAnswer]


class MockupsFeedbackAttempt(AnswerDeliveryProgress):
    display: NotRequired[FeedbackWords]
    draft: NotRequired[DraftMatch]


class MockupsFeedback(ImageFeedbackReference):
    attempts: dict[str, MockupsFeedbackAttempt]


def feedback_round(answered: set[str]) -> str:
    return sha256("\n".join(sorted(answered)).encode()).hexdigest()


class DraftMatch(NamedTuple):
    action: str
    round_id: str | None
    words_digest: str


class SavedDraftStatus(Enum):
    NO_MATCH = "the saved answer does not match a draft"


@dataclass(frozen=True)
class AnswerDraft:
    action: str
    words: str
    round_id: str | None

    def key(self, folder: Path, registered_at: str) -> str:
        parts = [registered_at, self.action, self.words]
        if self.round_id is not None:
            parts.append(self.round_id)
        return review_keys.review_delivery_key(folder / RECORD, folder.name, json.dumps(parts))

    def matches(self, folder: Path, saved: ImageReference, attempt: AnswerDeliveryProgress, key: str) -> bool:
        return (self.key(folder, saved["registered_at"]) == key
                or bool(attempt.get("owner_feedback") and self.key(folder, "") == key))

    def match_fields(self) -> DraftMatch:
        # The browser hashes the same UTF-16 code units.
        digest = sha256(self.words.encode("utf-16-le", errors="surrogatepass")).hexdigest()
        return DraftMatch(self.action, self.round_id, digest)


def _saved_draft_match(folder: Path, saved: ImageReference, key: str,
                       attempt: ImageAnswer) -> DraftMatch | SavedDraftStatus:
    heading, _, words = attempt.get("words", "").partition("\n")
    delivery_key, separator, submitted_round = key.partition("/")
    for action, label in ANSWERS.items():
        if heading == f"Image {saved['id']}: {label}":
            rounds = (submitted_round,) if separator else (feedback_round(set(attempt["answered"])), None)
            for round_id in rounds:
                draft = AnswerDraft(action, words, round_id)
                if draft.matches(folder, saved, attempt, delivery_key):
                    return draft.match_fields()
    return SavedDraftStatus.NO_MATCH


def image_reference(fields: dict[str, object], identity: str) -> ImageReference:
    if (fields.get("id") != identity or not isinstance(owner := fields.get("owner"), str)
            or not isinstance(registered := fields.get("registered_at"), str)):
        raise ValueError(f"{identity}: invalid image record")
    reference: ImageReference = {"id": identity, "owner": owner, "registered_at": registered}
    if "list_item" in fields:
        item = fields["list_item"]
        if not isinstance(item, str) or not _LIST_ITEM_ID.fullmatch(item):
            raise ValueError(f"{identity}: invalid List item id")
        reference["list_item"] = item
    if "list_keeper" in fields:
        keeper = fields["list_keeper"]
        if (not isinstance(keeper, str) or not keeper or keeper in (".", "..")
                or Path(keeper).name != keeper or "list_item" not in fields):
            raise ValueError(f"{identity}: invalid List producer id")
        reference["list_keeper"] = keeper
    return reference


def new_answers(record: ImageRecord) -> ImageAnswers:
    answers: ImageAnswers = {"id": record["id"], "owner": record["owner"], "registered_at": record["registered_at"],
                             "heading": {"title": record["title"], "look_for": record["look_for"]},
                             "attempts": {}}
    if "list_item" in record:
        answers["list_item"] = record["list_item"]
    if "list_keeper" in record:
        answers["list_keeper"] = record["list_keeper"]
    return answers


def _answers_path(directory: Path, identity: str) -> Path:
    if not IDENTITY.fullmatch(identity):
        raise ValueError("Invalid image ID.")
    return directory / f"{_ANSWERS_PREFIX}{identity}.json"


def _page_answers_path(directory: Path, identity: str) -> Path:
    return directory / f"{_PAGE_ANSWERS_PREFIX}{identity}.index"


def is_removed(folder: Path) -> bool:
    """Check the removal marker for a picture."""
    try:
        _ = (folder / REMOVED).lstat()
    except FileNotFoundError:
        return False
    return True


def saved_answer_ids(directory: Path) -> Iterator[str]:
    try:
        with os.scandir(directory) as listing:
            identities = [entry.name[len(_ANSWERS_PREFIX):-len(".json")] for entry in listing
                          if entry.name.startswith(_ANSWERS_PREFIX) and entry.name.endswith(".json")
                          and not entry.is_symlink()]
    except FileNotFoundError:
        return
    yield from sorted(identity for identity in identities if IDENTITY.fullmatch(identity))


def deleted_answer_ids(directory: Path) -> Iterator[str]:
    """Find saved answers for missing records."""
    for identity in saved_answer_ids(directory):
        folder = directory / identity
        if folder.is_symlink():
            continue
        try:
            _ = (folder / RECORD).lstat()
        except FileNotFoundError:
            yield identity
        except OSError:
            continue


def _texts(value: object) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(text, str) for text in cast(list[object], value)):
        raise ValueError("Expected a list of text values in the image answer record.")
    return cast(list[str], value)


def _image_heading(title: object, lines: object, identity: str) -> ImageHeading:
    if (not isinstance(title, str) or not isinstance(lines, list)
            or not all(isinstance(line, str) for line in cast(list[object], lines))):
        raise ValueError(f"{identity}: invalid image title or look-for points")
    return {"title": title, "look_for": cast(list[str], lines)}


def _review_brief(value: object) -> ImageReviewBrief:
    brief: ImageReviewBrief = {}
    if isinstance(value, dict):
        fields = cast(dict[str, object], value)
        for key in ("purpose", "changes", "decision"):
            answer = fields.get(key)
            if isinstance(answer, str) and (answer := answer.strip()):
                brief[key] = answer
    return brief


def read_answers(directory: Path, identity: str) -> ImageAnswers:
    """Read the saved picture reference and answer attempts."""
    return _answer_fields(delivery_state.read_fields(_answers_path(directory, identity)), identity)


def _answer_fields(fields: dict[str, object], identity: str) -> ImageAnswers:
    answers: ImageAnswers = {**_answer_history(fields, identity), "attempts": {}}
    for key, attempt in _answer_attempts(fields, identity):
        if not isinstance(message := attempt.get("message"), str):
            raise ValueError(f"{identity}: missing image answer message")
        saved: ImageAnswer = {**_delivery_progress(attempt, identity), "message": message}
        if "picture_recipients" in attempt:
            saved["picture_recipients"] = cast(dict[str, list[str]], attempt["picture_recipients"])
        if "words" in attempt:
            if not isinstance(words := attempt["words"], str):
                raise ValueError(f"{identity}: invalid image answer words")
            saved["words"] = words
        if attempt.get("pending") is True:
            saved["pending"] = True
        if "redirected" in attempt:
            redirected = attempt["redirected"]
            if not isinstance(redirected, dict) or not all(
                    isinstance(recipient, str) and isinstance(reason, str)
                    for recipient, reason in cast(dict[object, object], redirected).items()):
                raise ValueError(f"{identity}: invalid image answer routes")
            saved["redirected"] = cast(dict[str, str], redirected)
        answers["attempts"][key] = saved
    return answers


def _answer_attempts(fields: dict[str, object], identity: str) -> Iterator[tuple[str, dict[str, object]]]:
    attempts = fields.get("attempts")
    if not isinstance(attempts, dict):
        raise ValueError(f"{identity}: invalid image answer record")
    for key, attempt in cast(dict[str, object], attempts).items():
        if not isinstance(attempt, dict):
            raise ValueError(f"{identity}: invalid image answer attempt")
        yield key, cast(dict[str, object], attempt)


def _feedback_reference(fields: dict[str, object], identity: str) -> ImageFeedbackReference:
    reference: ImageFeedbackReference = {**image_reference(fields, identity)}
    if "heading" in fields:
        value = fields["heading"]
        if not isinstance(value, dict):
            raise ValueError(f"{identity}: invalid image heading")
        heading = cast(dict[str, object], value)
        reference["heading"] = _image_heading(heading.get("title"), heading.get("look_for"), identity)
    return reference


def _answer_history(fields: dict[str, object], identity: str) -> ImageAnswerHistory:
    answers: ImageAnswerHistory = {**_feedback_reference(fields, identity)}
    if "replaced_by" in fields:
        newer = fields["replaced_by"]
        if not isinstance(newer, str) or not IDENTITY.fullmatch(newer):
            raise ValueError(f"{identity}: invalid newer image id")
        answers["replaced_by"] = newer
    return answers


def _delivery_progress(fields: dict[str, object], identity: str) -> AnswerDeliveryProgress:
    progress: AnswerDeliveryProgress = {"answered": _texts(fields.get("answered")),
                                        "recipients": _texts(fields.get("recipients")),
                                        "confirmed": _texts(fields.get("confirmed"))}
    if fields.get("owner_feedback") is True:
        progress["owner_feedback"] = True
    if "waits" in fields:
        waits = fields["waits"]
        if not isinstance(waits, dict):
            raise ValueError(f"{identity}: invalid image answer waits")
        progress["waits"] = {recipient: HandoffWait(wait) for recipient, wait in cast(dict[str, str], waits).items()}
    return progress


class AnswerFileRevision(NamedTuple):
    device: int
    inode: int
    size: int
    modified_ns: int
    changed_ns: int


def _answer_file_revision(path: Path) -> AnswerFileRevision:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{path.name}: not a regular image answer file")
    return _file_revision(info)


def _file_revision(info: os.stat_result) -> AnswerFileRevision:
    return AnswerFileRevision(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class AnswerFileUnavailable(Enum):
    UNAVAILABLE = "the answer file or its index is unavailable"


class MockupsFeedbackRevision(NamedTuple):
    identity: str
    source: AnswerFileRevision | AnswerFileUnavailable
    index_file: AnswerFileRevision | AnswerFileUnavailable


@dataclass(frozen=True)
class InvalidMockupsIndex:
    reason: str


_INDEX_BEHIND = InvalidMockupsIndex("The index describes an older answer revision.")


def _available_revision(path: Path) -> AnswerFileRevision | AnswerFileUnavailable:
    try:
        return _answer_file_revision(path)
    except (OSError, ValueError):
        return AnswerFileUnavailable.UNAVAILABLE


def mockups_feedback_revisions(directory: Path) -> tuple[MockupsFeedbackRevision, ...]:
    return tuple(MockupsFeedbackRevision(identity, _available_revision(_answers_path(directory, identity)),
                                        _available_revision(_page_answers_path(directory, identity)))
                 for identity in saved_answer_ids(directory))


class _IndexBehindAnswers(ValueError):
    """The index does not describe the current answer file yet."""


def read_page_answers(directory: Path, identity: str) -> MockupsFeedback:
    """Read the index only when it matches the current answer file.

    `write_answers` publishes the answer file and then its index under the image lock. A read between the two
    finds the index behind, so it reads again after the writer releases the lock. Do not call it under that lock.
    """
    try:
        return _read_current_page_answers(directory, identity)
    except _IndexBehindAnswers:
        with file_lock.exclusive(directory / LOCK):
            return _read_current_page_answers(directory, identity)


def _read_current_page_answers(directory: Path, identity: str) -> MockupsFeedback:
    path = _answers_path(directory, identity)
    revision = _answer_file_revision(path)
    try:
        index_revision = _answer_file_revision(_page_answers_path(directory, identity))
        index = _read_page_answers(directory, identity, revision, index_revision)
    except FileNotFoundError as error:
        raise _IndexBehindAnswers(f"{identity}: the Mockups answer index is unavailable: {error}") from error
    except (OSError, ValueError) as error:
        raise ValueError(f"{identity}: the Mockups answer index is unavailable: {error}") from error
    if isinstance(index, InvalidMockupsIndex):
        failure = _IndexBehindAnswers if index is _INDEX_BEHIND else ValueError
        raise failure(f"{identity}: the Mockups answer index is unavailable: {index.reason}")
    if _answer_file_revision(path) != revision:
        raise _IndexBehindAnswers(f"{identity}: the answer file changed during the index read")
    return index


@dataclass(frozen=True)
class FeedbackWords:
    path: Path
    revision: AnswerFileRevision
    offset: int
    length: int
    digest: str

    def read(self) -> str:
        return _read_feedback_words(self)


@lru_cache(maxsize=256)
def _read_feedback_words(words: FeedbackWords) -> str:
    with words.path.open("rb", buffering=0) as source:
        if _file_revision(os.fstat(source.fileno())) != words.revision:
            raise ValueError(f"{words.path.name}: the Mockups index changed")
        _ = source.seek(words.offset)
        data = source.read(words.length)
    if data is None or len(data) != words.length or sha256(data).hexdigest() != words.digest:
        raise ValueError(f"{words.path.name}: invalid Mockups answer words")
    return data.decode("utf-8", errors="surrogatepass")


@lru_cache(maxsize=2048)
def _read_page_answers(directory: Path, identity: str, revision: AnswerFileRevision,
                       index_revision: AnswerFileRevision) -> MockupsFeedback | InvalidMockupsIndex:
    path = _page_answers_path(directory, identity)
    try:
        with path.open("rb", buffering=0) as source:
            if _file_revision(os.fstat(source.fileno())) != index_revision:
                raise OSError(f"{path.name}: the Mockups index changed")
            header = _FEEDBACK_HEADER.fullmatch(source.read(_FEEDBACK_HEADER_SIZE) or b"")
            if header is None:
                return InvalidMockupsIndex("The index header is invalid.")
            size = int(header[1], 16)
            if size > index_revision.size - _FEEDBACK_HEADER_SIZE:
                return InvalidMockupsIndex("The index metadata is incomplete.")
            metadata = source.read(size) or b""
        if sha256(metadata).hexdigest().encode("ascii") != header[2]:
            return InvalidMockupsIndex("The index metadata does not match its checksum.")
        fields = cast(object, json.loads(metadata))
        if not isinstance(fields, dict):
            return InvalidMockupsIndex("The index metadata is invalid.")
        fields = cast(dict[str, object], fields)
        if fields.get("revision") != list(revision):
            return _INDEX_BEHIND
        return _mockups_feedback(fields, identity, path, index_revision, _FEEDBACK_HEADER_SIZE + size)
    except (ValueError, RecursionError) as error:
        return InvalidMockupsIndex(str(error))


def _mockups_feedback(fields: dict[str, object], identity: str, path: Path,
                      revision: AnswerFileRevision, offset: int) -> MockupsFeedback:
    feedback: MockupsFeedback = {**_feedback_reference(fields, identity), "attempts": {}}
    for key, attempt in _answer_attempts(fields, identity):
        preview: MockupsFeedbackAttempt = {**_delivery_progress(attempt, identity)}
        if "draft" in attempt:
            preview["draft"] = _draft_match(attempt["draft"])
        if "display" in attempt:
            length, digest = _display_span(attempt["display"], revision.size - offset)
            preview["display"] = FeedbackWords(path, revision, offset, length, digest)
            offset += length
        elif answer_needs_delivery(preview):
            raise ValueError(f"{identity}: missing Mockups answer words")
        feedback["attempts"][key] = preview
    if offset != revision.size:
        raise ValueError(f"{identity}: invalid Mockups display size")
    return feedback


def _draft_match(value: object) -> DraftMatch:
    fields = cast(list[object], value) if isinstance(value, list) else []
    if len(fields) == 3:
        action, round_id, digest = fields
        if (isinstance(action, str) and action in ANSWERS and (round_id is None or isinstance(round_id, str))
                and isinstance(digest, str) and _HEX_DIGEST.fullmatch(digest)):
            return DraftMatch(action, round_id, digest)
    raise ValueError("Invalid Mockups draft match.")


def _display_span(value: object, remaining: int) -> tuple[int, str]:
    fields = cast(list[object], value) if isinstance(value, list) else []
    if len(fields) == 2:
        length, digest = fields
        if type(length) is int and 0 <= length <= remaining and isinstance(digest, str) and _HEX_DIGEST.fullmatch(digest):
            return length, digest
    raise ValueError("Invalid Mockups display span.")


def answer_needs_delivery(attempt: AnswerDeliveryProgress) -> bool:
    return not attempt["recipients"] or any(recipient not in attempt["confirmed"] for recipient in attempt["recipients"])


@dataclass(frozen=True)
class LivePicture:
    identity: str


class PictureUnavailable(Enum):
    DELETED = "no picture or live replacement"
    REPLACEMENT_UNAVAILABLE = "the replacement data is unavailable"


class ReplacementDataUnavailable(OSError):
    """The picture is gone and its replacement data cannot be read."""


class PictureRecordReadError(OSError):
    """An existing picture has an unreadable record."""

    def __init__(self, folder: Path) -> None:
        super().__init__(f"Cannot read the picture record in {folder}.")
        self.identity: str = folder.name


def _saved_replacement(directory: Path, identity: str) -> str:
    try:
        return read_answers(directory, identity).get("replaced_by", "")
    except (FileNotFoundError, ValueError):
        return ""


def picture_replacement_chain(directory: Path, identity: str, *,
                              replacement: Callable[[Path, str], str] = _saved_replacement) -> Iterator[str]:
    """Yield each picture ID before reading its replacement."""
    seen: set[str] = set()
    while identity and identity not in seen:
        seen.add(identity)
        yield identity
        identity = replacement(directory, identity)


def page_picture_link_destination(directory: Path, identity: str) -> LivePicture | PictureUnavailable:
    try:
        return picture_link_destination(directory, identity, replacement=_page_replacement)
    except ReplacementDataUnavailable:
        return PictureUnavailable.REPLACEMENT_UNAVAILABLE


def picture_link_destination(directory: Path, identity: str, *,
                             replacement: Callable[[Path, str], str] = _saved_replacement
                             ) -> LivePicture | PictureUnavailable:
    """Find the first picture with a readable record in the replacement chain."""
    for current in picture_replacement_chain(directory, identity, replacement=replacement):
        folder = directory / current
        # Replacement saves the answers before it removes the picture folder.
        try:
            mode = folder.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError as error:
            raise PictureRecordReadError(folder) from error
        try:
            if not stat.S_ISDIR(mode):
                raise ValueError("Expected a picture folder.")
            _ = read_record(folder)
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            raise PictureRecordReadError(folder) from error
        return LivePicture(current)
    return PictureUnavailable.DELETED


def approved_at(identity: str) -> datetime | None:
    """Return when the last Mockups page answer for the picture said approved, or None."""
    if not IDENTITY.fullmatch(identity):
        return None
    directory = change_routing.review_root() / IMAGES_FOLDER
    try:
        answers = read_answers(directory, identity)
        saved = _answers_path(directory, identity).stat().st_mtime
    except (OSError, ValueError):
        return None
    last = next(reversed(answers["attempts"].values()), None)
    if last is None or last["message"].partition("\n")[0] != ANSWER_PREFIX + APPROVED_ANSWER:
        return None
    return datetime.fromtimestamp(saved, UTC)


class ReplacementHeader(Enum):
    UNAVAILABLE = "the answer has no replacement header for this revision"


@lru_cache(maxsize=2048)
def _published_replacement(path: Path, revision: AnswerFileRevision) -> str | ReplacementHeader:
    with path.open("rb", buffering=0) as source:
        if _file_revision(os.fstat(source.fileno())) != revision:
            raise OSError(f"{path.name}: the answer file changed")
        data = source.read(_REPLACEMENT_HEADER_SIZE) or b""
    if (header := _REPLACEMENT_HEADER.fullmatch(data)) is None or int(header[1], 16) != revision.size:
        return ReplacementHeader.UNAVAILABLE
    return "" if header[2] == b"------------" else header[2].decode("ascii")


def _legacy_replacement_path(directory: Path, identity: str) -> Path:
    return directory / f"{_LEGACY_REPLACEMENT_PREFIX}{identity}.index"


def _legacy_replacement(directory: Path, identity: str, revision: AnswerFileRevision) -> str:
    with _legacy_replacement_path(directory, identity).open("rb", buffering=0) as source:
        raw = source.read(256)
    if raw is None or len(raw) == 256:
        raise ValueError(f"{identity}: invalid replacement data")
    value = cast(object, json.loads(raw))
    fields = cast(list[object], value) if isinstance(value, list) else []
    if len(fields) == 2:
        source_revision, replacement = fields
        if source_revision == list(revision) and isinstance(replacement, str):
            if not replacement or IDENTITY.fullmatch(replacement):
                return replacement
    raise ValueError(f"{identity}: invalid replacement data")


def _page_replacement(directory: Path, identity: str) -> str:
    path = _answers_path(directory, identity)
    sys.audit("review_links.source", path)
    try:
        try:
            revision = _answer_file_revision(path)
        except FileNotFoundError:
            return ""
        replacement = _published_replacement(path, revision)
        if replacement is ReplacementHeader.UNAVAILABLE:
            replacement = _legacy_replacement(directory, identity, revision)
        if _answer_file_revision(path) != revision:
            raise OSError(f"{path.name}: the answer file changed")
        return replacement
    except (OSError, ValueError, RecursionError) as error:
        raise ReplacementDataUnavailable(f"{identity}: {error}") from error


def write_answers(directory: Path, answers: ImageAnswers) -> None:
    """Publish the answer and replacement together while the caller holds the image lock."""
    identity = answers["id"]
    path = _answers_path(directory, identity)
    body = json.dumps(answers).encode()[1:]
    size = _REPLACEMENT_HEADER_SIZE + len(body)
    replacement = answers.get("replaced_by", "------------")
    header = f'{{"_picture_revision":"{size:016x}:{replacement}",'.encode("ascii")
    atomic_file.write_bytes_atomic(path, header + body, mode=0o600)
    try:
        _publish_feedback_index(directory, answers, _answer_file_revision(path))
    except (OSError, ValueError, RecursionError) as error:
        print(f"review-links Mockups index for {identity}: {error}", file=sys.stderr)


def _publish_feedback_index(directory: Path, saved: ImageAnswers, revision: AnswerFileRevision) -> None:
    identity = saved["id"]
    attempts: dict[str, dict[str, object]] = {}
    display: list[bytes] = []
    for key, answer in saved["attempts"].items():
        pending = answer_needs_delivery(answer)
        draft = _saved_draft_match(directory / identity, saved, key, answer)
        if not (pending or isinstance(draft, DraftMatch) or answer.get("waits")):
            continue
        attempt: dict[str, object] = dict(_delivery_progress(dict(answer), identity))
        if isinstance(draft, DraftMatch):
            attempt["draft"] = draft
        if pending:
            words = answer.get("words", answer["message"]).encode("utf-8", errors="surrogatepass")
            attempt["display"] = (len(words), sha256(words).hexdigest())
            display.append(words)
        attempts[key] = attempt
    reference = _feedback_reference(dict(saved), identity)
    metadata = json.dumps({**reference, "attempts": attempts, "revision": revision},
                          separators=(",", ":")).encode()
    header = f"M2 {len(metadata):016x} {sha256(metadata).hexdigest()}\n".encode("ascii")
    atomic_file.write_locked_atomic(_page_answers_path(directory, identity), b"".join((header, metadata, *display)),
                                   mode=0o600)


class InvalidAnswerRevision(Enum):
    INVALID = "the saved answer cannot be decoded"


@dataclass(frozen=True)
class AnswerInspection:
    revision: AnswerFileRevision
    retry_keys: tuple[str, ...] | InvalidAnswerRevision


@dataclass(frozen=True)
class AnswerRetryScan:
    saved_ids: frozenset[str]
    retry_keys: dict[str, tuple[str, ...]]
    complete: bool


@lru_cache(maxsize=2048)
def _verify_feedback_words(spans: tuple[FeedbackWords, ...]) -> None:
    for words in spans:
        _ = words.read()


class AnswerMaintenance:
    """Inspect saved answers outside requests and repair their page files."""

    def __init__(self) -> None:
        self.inspected: dict[str, AnswerInspection] = {}

    def refresh(self, directory: Path, *, stopping: Callable[[], bool] = lambda: False) -> AnswerRetryScan:
        identities = frozenset(saved_answer_ids(directory))
        for identity in self.inspected.keys() - identities:
            del self.inspected[identity]
        retry_keys: dict[str, tuple[str, ...]] = {}
        complete = True
        for identity in sorted(identities):
            if stopping():
                complete = False
                break
            try:
                complete = self._inspect(directory, identity) and complete
                inspection = self.inspected[identity]
                if isinstance(inspection.retry_keys, tuple):
                    retry_keys[identity] = inspection.retry_keys
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links Mockups answer for {identity}: {error}", file=sys.stderr)
                complete = False
        return AnswerRetryScan(identities, retry_keys, complete)

    def _inspect(self, directory: Path, identity: str) -> bool:
        """Return False when the page files still need a repair."""
        source = _answers_path(directory, identity)
        revision = _answer_file_revision(source)
        previous = self.inspected.get(identity)
        if previous is not None and previous.revision != revision:
            del self.inspected[identity]
            previous = None
        if previous is not None and previous.retry_keys is InvalidAnswerRevision.INVALID:
            return True

        repair_index = not _feedback_index_valid(directory, identity)
        repair_replacement = not _replacement_data_valid(directory, identity, revision)
        if previous is not None and not repair_index and not repair_replacement:
            return True
        try:
            saved = read_answers(directory, identity)
        except (ValueError, RecursionError) as error:
            if _answer_file_revision(source) == revision:
                self.inspected[identity] = AnswerInspection(revision, InvalidAnswerRevision.INVALID)
            raise ValueError(f"Invalid saved answer: {error}") from error
        if _answer_file_revision(source) != revision:
            raise OSError(f"{source.name}: the answer file changed")
        keys = tuple(key for key, answer in saved["attempts"].items()
                     if answer_needs_delivery(answer) or answer.get("waits"))
        self.inspected[identity] = AnswerInspection(revision, keys)
        if repair_index or repair_replacement:
            try:
                self._repair(directory, saved, revision, repair_index, repair_replacement)
            except (OSError, ValueError, RecursionError) as error:
                print(f"review-links Mockups index for {identity}: {error}", file=sys.stderr)
                return False
        return True

    @staticmethod
    def _repair(directory: Path, saved: ImageAnswers, revision: AnswerFileRevision,
                repair_index: bool, repair_replacement: bool) -> None:
        identity = saved["id"]
        with file_lock.exclusive(directory / LOCK):
            if _answer_file_revision(_answers_path(directory, identity)) != revision:
                return
            if repair_index:
                _publish_feedback_index(directory, saved, revision)
            if repair_replacement:
                atomic_file.write_locked_atomic(_legacy_replacement_path(directory, identity),
                                               json.dumps((revision, saved.get("replaced_by", ""))), mode=0o600)


def _feedback_index_valid(directory: Path, identity: str) -> bool:
    try:
        feedback = read_page_answers(directory, identity)
        _verify_feedback_words(tuple(attempt["display"] for attempt in feedback["attempts"].values()
                                     if "display" in attempt))
    except (OSError, ValueError, RecursionError):
        return False
    return True


def _replacement_data_valid(directory: Path, identity: str, revision: AnswerFileRevision) -> bool:
    try:
        if _published_replacement(_answers_path(directory, identity), revision) is ReplacementHeader.UNAVAILABLE:
            _ = _legacy_replacement(directory, identity, revision)
    except (OSError, ValueError, RecursionError):
        return False
    return True


def _sequence(value: object, record: ImageRecord) -> list[SequenceImage]:
    """Read a sequence: two or more named images in its folder, the first one in file, and no pair."""
    steps = cast(list[object], value) if isinstance(value, list) else []
    images: list[SequenceImage] = []
    for step in steps:
        fields = cast(dict[str, object], step) if isinstance(step, dict) else {}
        file, name = fields.get("file"), fields.get("name")
        if (not isinstance(file, str) or not isinstance(name, str) or not name.strip()
                or Path(file).name != file or file.startswith(".")):
            break
        images.append({"file": file, "name": name})
    if (len(images) != len(steps) or len(images) < 2 or images[0]["file"] != record["file"]
            or "before" in record or len({image["file"] for image in images}) != len(images)):
        raise ValueError(f"{record['id']}: invalid image sequence")
    return images


def read_record(folder: Path) -> ImageRecord:
    if folder.is_symlink() or (folder / RECORD).is_symlink():
        raise ValueError(f"{folder.name}: not a regular image record")
    fields = delivery_state.read_fields(folder / RECORD)
    title = fields.get("title", fields.get("caption"))
    if not isinstance(file := fields.get("file"), str) or not isinstance(subject := fields.get("subject"), str):
        raise ValueError(f"{folder.name}: invalid image record")
    record: ImageRecord = {**image_reference(fields, folder.name), "file": file, "subject": subject,
                           **_image_heading(title, fields.get("look_for", []), folder.name)}
    if brief := _review_brief(fields.get("review_brief")):
        record["review_brief"] = brief
    for key in ("before", "feedback_at"):
        value = fields.get(key)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{folder.name}: invalid image record")
    if isinstance(before := fields.get("before"), str):
        record["before"] = before
    if "sequence" in fields:
        record["sequence"] = _sequence(fields["sequence"], record)
    if isinstance(feedback_at := fields.get("feedback_at"), str):
        record["feedback_at"] = feedback_at
    if "question_pictures" in fields:
        record["question_pictures"] = cast(dict[str, dict[str, str]], fields["question_pictures"])
    if "questions" in fields:
        questions = fields["questions"]
        if not isinstance(questions, list):
            raise ValueError(f"{folder.name}: invalid image questions")
        checked = [question_record.read(question) for question in cast(list[object], questions)]
        if len({question.question_id for question in checked}) != len(checked):
            raise ValueError(f"{folder.name}: duplicate question id")
        record["questions"] = [question_record.stored(question) for question in checked]
    return record


def write_record(folder: Path, record: ImageRecord) -> None:
    # Older services require a caption. Keep all the text if they save the record.
    caption = "\n".join((record["title"], *look_for_message_lines(record)))
    atomic_file.write_bytes_atomic(folder / RECORD, json.dumps({**record, "caption": caption}).encode("utf-8"), mode=0o600)


def look_for_message_lines(record: ImageHeading) -> tuple[str, ...]:
    lines = record["look_for"]
    return ("Look for:", *(f"- {line}" for line in lines)) if lines else ()


@dataclass(frozen=True)
class ImageQuestionStore:
    """Keep question changes and the answer's return mark in one image write."""

    root: Path

    def folder(self, item: str) -> Path:
        if not IDENTITY.fullmatch(item):
            raise question_record.AnswerRefused('not an image id')
        folder = self.root / item
        if folder.is_symlink() or not folder.is_dir() or is_removed(folder):
            raise question_record.AnswerRefused(f'no image {item}')
        return folder

    def questions(self, item: str) -> tuple[question_record.Question, ...]:
        record = read_record(self.folder(item))
        return tuple(question_record.read(question) for question in record.get('questions', []))

    def add(self, item: str, question: question_record.Question) -> None:
        with file_lock.exclusive(self.root / LOCK):
            folder = self.folder(item)
            record = read_record(folder)
            questions = [question_record.read(saved) for saved in record.get('questions', [])]
            if any(saved.question_id == question.question_id for saved in questions):
                raise question_record.AnswerRefused('This image already has that question id.')
            record['questions'] = [question_record.stored(saved) for saved in (*questions, question)]
            write_record(folder, record)

    def set_answer(self, item: str, question_id: str, answer: question_record.Answer) -> None:
        folder = self.folder(item)
        with file_lock.exclusive(question_record.lock_path(folder / RECORD, question_id)), file_lock.exclusive(self.root / LOCK):
            record = read_record(folder)
            questions = [question_record.read(saved) for saved in record.get('questions', [])]
            current = next((question for question in questions if question.question_id == question_id), None)
            if current is None or current.answer is not None:
                raise question_record.AnswerRefused('This image has no open question with that id.')
            record['questions'] = [question_record.stored(question_record.Question(
                question.question_id, question.asked_at, question.words, answer)
                if question.question_id == question_id else question) for question in questions]
            _ = record.pop('feedback_at', None)
            write_record(folder, record)


def register_file(image: Path, folder: Path, title: str = "", owner: str = "", subject: str = "",
                  *, look_for: tuple[str, ...] = (), before: Path | None = None, identity: str = "",
                  private: bool = False, allow_video: bool = False, list_item: str | None = None, list_keeper: str | None = None,
                  sequence: tuple[tuple[Path, str], ...] = (),
                  review_brief: ImageReviewBrief | None = None) -> ImageRecord:
    """Publish one image, a pair or a sequence with one record and one atomic folder rename.

    A sequence names every image and its name in order, and image is its first image.
    """
    if list_item is not None and not _LIST_ITEM_ID.fullmatch(list_item):
        raise ValueError("Use a List item id such as L324.")
    if sequence and (len(sequence) < 2 or before is not None or sequence[0][0] != image):
        raise ValueError("A sequence has two or more images, starts with the image, and has no before image.")
    if before is not None:
        sources: tuple[tuple[str, Path], ...] = (("before", before), ("after", image))
    elif sequence:
        sources = tuple((f"image-{index}", source) for index, (source, _) in enumerate(sequence, 1))
    else:
        sources = (("image", image),)
    for _, source in sources:
        if source.suffix.casefold() in VIDEO_SUFFIXES:
            if not allow_video or before is not None or sequence:
                raise ValueError(VIDEO_RULE)
        elif source.suffix.casefold() not in SUFFIXES:
            raise ValueError(f"{source}: use one of {', '.join(sorted(SUFFIXES))}")
        if not source.is_file():
            raise ValueError(f"{source}: no such image file")
    identity = identity or secrets.token_hex(6)
    if not IDENTITY.fullmatch(identity):
        raise ValueError("Invalid image ID.")
    folder.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    draft = folder / (DRAFT_PREFIX + identity + "-" + secrets.token_hex(8))
    draft.mkdir(mode=0o700 if private else 0o755)
    try:
        files = {stem: stem + source.suffix.casefold() for stem, source in sources}
        # The last source is the after image of a pair, or the single image; a sequence shows its first image.
        record: ImageRecord = {"id": identity, "file": files[sources[0 if sequence else -1][0]],
                               "title": title.strip(), "look_for": list(look_for), "owner": owner, "subject": subject,
                               "registered_at": datetime.now(UTC).isoformat(timespec="seconds")}
        if brief := _review_brief(review_brief):
            record["review_brief"] = brief
        if "before" in files:
            record["before"] = files["before"]
        if sequence:
            record["sequence"] = [{"file": files[stem], "name": name.strip()}
                                  for (stem, _), (_, name) in zip(sources, sequence, strict=True)]
        if list_item is not None:
            record["list_item"] = list_item
        if list_keeper is not None:
            record["list_keeper"] = list_keeper
        for stem, source in sources:
            target = draft / files[stem]
            if private:
                atomic_file.write_bytes_atomic(target, source.read_bytes(), mode=0o600)
            else:
                _ = shutil.copyfile(source, target)
        write_record(draft, record)
        # The page shows a folder only after its images and record are complete.
        _ = draft.rename(folder / identity)
    except BaseException:
        shutil.rmtree(draft, ignore_errors=True)
        raise
    return record


def register_change(image: Path) -> str:
    """Register a temporary image for a change review row."""
    return register_file(image, change_routing.review_root().resolve() / CHANGE_FOLDER)["id"]


def _checked_image_file(folder: Path) -> Path | None:
    """Return the checked image file of a store folder, or None."""
    try:
        record = read_record(folder)
        file = folder / record["file"]
        if file.name != record["file"] or file.suffix not in SUFFIXES or file.is_symlink() or not file.is_file():
            return None
    except (OSError, ValueError):
        return None
    return file


def change_image(root: Path, identity: str) -> str:
    """Return the public path of a registered change image, or an empty string."""
    if not IDENTITY.fullmatch(identity):
        return ""
    file = _checked_image_file(root / CHANGE_FOLDER / identity)
    return f"/{CHANGE_FOLDER}/{identity}/{file.name}" if file is not None else ""


def registered_change_digest(identity: str) -> str:
    """Hash the image that the change store published."""
    folder = change_routing.review_root().resolve() / CHANGE_FOLDER
    image = _checked_image_file(folder / identity) if IDENTITY.fullmatch(identity) else None
    if image is None:
        raise ValueError(f"{identity}: no such change image")
    with image.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def copy_page_image(identity: str) -> str:
    """Copy a Mockups page file into the change store and return its new id, or an empty string."""
    if not IDENTITY.fullmatch(identity):
        return ""
    file = _checked_image_file(change_routing.review_root() / IMAGES_FOLDER / identity)
    if file is None:
        return ""
    try:
        return register_change(file)
    except (OSError, ValueError):
        return ""


def remove_change(root: Path, identity: str) -> None:
    """Delete a change image after a verdict."""
    if IDENTITY.fullmatch(identity):
        folder = root / CHANGE_FOLDER / identity
        if folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder)


def register_output(output: Path) -> str:
    """Render command output as a dark terminal image and register it."""
    return capture_output(output).identity


@dataclass(frozen=True)
class RegisteredOutput:
    identity: str
    input_digest: str


def capture_output(output: Path) -> RegisteredOutput:
    """Register an image and hash the input that produced it."""
    data = output.read_bytes()
    text = data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n").expandtabs(4)
    lines = text.splitlines() or [""]
    width = min(1440, max(640, max(map(len, lines)) * 9 + 48))
    with tempfile.TemporaryDirectory(prefix="change-output-") as temporary:
        folder = Path(temporary)
        page = folder / "output.html"
        shot = folder / "output.png"
        _ = page.write_text('<!doctype html><meta charset="utf-8"><style>'
            + 'body{margin:0;padding:24px;background:#161b22;color:#e6edf3;box-sizing:border-box}'
            + 'pre{margin:0;font:15px/22px ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere}'
            + '</style><pre>' + html.escape(text) + '</pre><script>'
            + 'document.title="output-size:"+Math.ceil(document.body.getBoundingClientRect().height)'
            + '</script>', encoding="utf-8")
        chrome = ["google-chrome", "--headless", "--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage", "--hide-scrollbars",
            "--force-device-scale-factor=1",
            "--no-default-browser-check", "--no-first-run", f"--user-data-dir={folder / 'profile'}",
        ]
        measured = run_process_group([*chrome, f"--window-size={width},600", "--dump-dom", page.as_uri()], timeout=30)
        measured.check_returncode()
        size = re.search(r"<title>output-size:(\d+)</title>", measured.stdout)
        if size is None:
            raise ValueError("Chrome did not report the output page size")
        window_height = min(4096, max(MIN_OUTPUT_IMAGE_HEIGHT, int(size[1])))
        run_process_group([*chrome, f"--window-size={width},{window_height}", f"--screenshot={shot}", page.as_uri()],
                          timeout=30).check_returncode()
        return RegisteredOutput(register_change(shot), sha256(data).hexdigest())


def images_root(root: Path) -> Path:
    return root / IMAGES_FOLDER


@lru_cache(maxsize=None)
def _kept_reference(folder: Path) -> ImageReference:
    """Keep the item link of a picture. The link does not change after registration."""
    return image_reference(delivery_state.read_fields(folder / RECORD), folder.name)


def _picture_folders(directory: Path) -> list[Path]:
    with os.scandir(directory) as listing:
        return [Path(entry.path) for entry in sorted(listing, key=lambda entry: entry.name)
                if IDENTITY.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False)]


def linked_pictures(directory: Path, *, stopping: Callable[[], bool] = lambda: False) -> dict[str, list[ImageReference]]:
    """Group the pictures by the List item in their record, oldest first. Skip unreadable records."""
    try:
        folders = _picture_folders(directory)
    except OSError:
        return {}
    references: list[ImageReference] = []
    for folder in folders:
        if stopping():
            return {}
        try:
            references.append(_kept_reference(folder))
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            continue
    linked: dict[str, list[ImageReference]] = {}
    for reference in sorted(references, key=lambda reference: reference["registered_at"]):
        if "list_item" in reference:
            linked.setdefault(reference["list_item"], []).append(reference)
    return linked


def records(root: Path, *, include_removed: bool = False,
            unavailable: set[str] | None = None, unreadable: set[str] | None = None) -> list[ImageRecord]:
    """Read registered images in order. Report unreadable records and skip them."""
    found: list[ImageRecord] = []
    try:
        folders = _picture_folders(images_root(root))
    except FileNotFoundError:
        return found
    except OSError:
        if unavailable is None:
            raise
        unavailable.add('image records')
        return found
    for picture in folders:
        try:
            if include_removed or not is_removed(picture):
                found.append(read_record(picture))
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            print(f"review-links images: {error}", file=sys.stderr)
            if unreadable is not None and not isinstance(error, FileNotFoundError):
                unreadable.add(picture.name)
            if unavailable is not None:
                unavailable.add(f'image {picture.name}')
    # A new image goes to the end, so the cards above it keep their places.
    return sorted(found, key=lambda record: record["registered_at"])
