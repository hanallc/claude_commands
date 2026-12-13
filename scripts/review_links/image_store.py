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
from typing import NotRequired, TypedDict, cast

from scripts.lib import atomic_file, file_lock
from scripts.lib.process_group import run_process_group
from scripts.message.send_result import HandoffWait
from scripts.production import change_routing, delivery_state
from scripts.review_links import question_record

CHANGE_FOLDER = "change-images"
IMAGES_FOLDER = "images"
RECORD = ".review-link-image.json"
REMOVED = "removed_from_mockups"
DRAFT_PREFIX = ".review-link-draft-"
SUFFIXES = frozenset((".png", ".jpg", ".jpeg", ".gif", ".webp"))
IDENTITY = re.compile(r"[0-9a-f]{12}")
_ANSWERS_PREFIX = ".review-link-image-answers-"
_PAGE_INDEX_START = b'{"mockups_page_bytes":"'
_PAGE_INDEX_FIELD = b'","mockups_page":'
_PAGE_INDEX_LENGTH_WIDTH = 20
_PAGE_INDEX_HEADER_SIZE = len(_PAGE_INDEX_START) + _PAGE_INDEX_LENGTH_WIDTH + len(_PAGE_INDEX_FIELD)
_LIST_ITEM_ID = re.compile(r"L[1-9][0-9]*")
LOCK = ".review-link-images.lock"
# The first line of a Mockups page answer message is this prefix and then the answer.
ANSWER_PREFIX = "From the user (via the Mockups page): "
APPROVED_ANSWER = "your image is approved."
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


class ImageAnswer(TypedDict):
    message: str
    words: NotRequired[str]
    answered: list[str]
    recipients: list[str]
    confirmed: list[str]
    owner_feedback: NotRequired[bool]
    pending: NotRequired[bool]
    waits: NotRequired[dict[str, HandoffWait]]
    redirected: NotRequired[dict[str, str]]


class ImageAnswers(ImageReference):
    heading: NotRequired[ImageHeading]
    attempts: dict[str, ImageAnswer]
    # A newer registration of the same picture removed this copy.
    replaced_by: NotRequired[str]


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
            raise ValueError(f"{identity}: invalid List keeper id")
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
    attempts = fields.get("attempts")
    if not isinstance(attempts, dict):
        raise ValueError(f"{identity}: invalid image answer record")
    answers: ImageAnswers = {**image_reference(fields, identity), "attempts": {}}
    if "heading" in fields:
        value = fields["heading"]
        if not isinstance(value, dict):
            raise ValueError(f"{identity}: invalid image heading")
        heading = cast(dict[str, object], value)
        answers["heading"] = _image_heading(heading.get("title"), heading.get("look_for"), identity)
    if "replaced_by" in fields:
        newer = fields["replaced_by"]
        if not isinstance(newer, str) or not IDENTITY.fullmatch(newer):
            raise ValueError(f"{identity}: invalid newer image id")
        answers["replaced_by"] = newer
    for key, attempt in cast(dict[str, object], attempts).items():
        if not isinstance(attempt, dict):
            raise ValueError(f"{identity}: invalid image answer attempt")
        fields = cast(dict[str, object], attempt)
        if not isinstance(message := fields.get("message"), str):
            raise ValueError(f"{identity}: missing image answer message")
        saved: ImageAnswer = {"message": message, "answered": _texts(fields.get("answered")),
                              "recipients": _texts(fields.get("recipients")),
                              "confirmed": _texts(fields.get("confirmed"))}
        if "words" in fields:
            words = fields["words"]
            if not isinstance(words, str):
                raise ValueError(f"{identity}: invalid image answer words")
            saved["words"] = words
        if fields.get("owner_feedback") is True:
            saved["owner_feedback"] = True
        if fields.get("pending") is True:
            saved["pending"] = True
        if "redirected" in fields:
            redirected = fields["redirected"]
            if not isinstance(redirected, dict) or not all(
                    isinstance(recipient, str) and isinstance(reason, str)
                    for recipient, reason in cast(dict[object, object], redirected).items()):
                raise ValueError(f"{identity}: invalid image answer routes")
            saved["redirected"] = cast(dict[str, str], redirected)
        if "waits" in fields:
            waits = fields["waits"]
            if not isinstance(waits, dict):
                raise ValueError(f"{identity}: invalid image answer waits")
            saved["waits"] = {recipient: HandoffWait(wait) for recipient, wait in cast(dict[str, str], waits).items()}
        answers["attempts"][key] = saved
    return answers


def read_page_answers(directory: Path, identity: str) -> ImageAnswers:
    """Read the saved page fields and reuse them while the file stays the same."""
    info = _answers_path(directory, identity).stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{identity}: not a regular image answer record")
    stamp = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return _read_page_answers(directory, identity, stamp)


@lru_cache(maxsize=2048)
def _read_page_answers(directory: Path, identity: str, _stamp: tuple[int, ...]) -> ImageAnswers:
    path = _answers_path(directory, identity)
    with path.open("rb", buffering=0) as source:
        header = source.read(_PAGE_INDEX_HEADER_SIZE)
        if header.startswith(_PAGE_INDEX_START) and header.endswith(_PAGE_INDEX_FIELD):
            try:
                length = int(header[len(_PAGE_INDEX_START):-len(_PAGE_INDEX_FIELD)])
                if 0 < length < os.fstat(source.fileno()).st_size - len(header):
                    fields = cast(object, json.loads(source.read(length)))
                    if isinstance(fields, dict):
                        return _answer_fields(cast(dict[str, object], fields), identity)
            except (ValueError, RecursionError):
                # A damaged index can still have valid saved answers.
                pass
    return read_answers(directory, identity)


@dataclass(frozen=True)
class LivePicture:
    identity: str


class PictureUnavailable(Enum):
    DELETED = "no picture or live replacement"


class PictureRecordReadError(OSError):
    """An existing picture has an unreadable record."""

    def __init__(self, folder: Path) -> None:
        super().__init__(f"Cannot read the picture record in {folder}.")
        self.identity: str = folder.name


def picture_replacement_chain(directory: Path, identity: str, *,
                              read_saved: Callable[[Path, str], ImageAnswers] = read_answers) -> Iterator[str]:
    """Yield each picture ID before reading its answers for the next ID."""
    seen: set[str] = set()
    while identity and identity not in seen:
        seen.add(identity)
        yield identity
        try:
            identity = read_saved(directory, identity).get("replaced_by", "")
        except (FileNotFoundError, ValueError):
            return


def picture_link_destination(directory: Path, identity: str, *,
                             read_saved: Callable[[Path, str], ImageAnswers] = read_answers
                             ) -> LivePicture | PictureUnavailable:
    """Find the first picture with a readable record in the replacement chain."""
    for current in picture_replacement_chain(directory, identity, read_saved=read_saved):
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


def write_answers(directory: Path, answers: ImageAnswers) -> None:
    # Publish the page index with the answers so both describe the same write.
    page_attempts: dict[str, ImageAnswer] = {}
    for key, attempt in answers["attempts"].items():
        page_attempt = attempt.copy()
        _ = page_attempt.pop("redirected", None)
        _ = page_attempt.pop("pending", None)
        if "words" in attempt:
            page_attempt["message"] = ""
        page_attempts[key] = page_attempt
    page: ImageAnswers = {**answers, "attempts": page_attempts}
    index = json.dumps(page, separators=(",", ":")).encode()
    length = f"{len(index):0{_PAGE_INDEX_LENGTH_WIDTH}d}".encode()
    complete = json.dumps(answers).encode()
    data = _PAGE_INDEX_START + length + _PAGE_INDEX_FIELD + index + b"," + complete[1:]
    atomic_file.write_bytes_atomic(_answers_path(directory, answers["id"]), data, mode=0o600)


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
        with file_lock.exclusive(self.root / LOCK):
            folder = self.folder(item)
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
                  private: bool = False, list_item: str | None = None, list_keeper: str | None = None,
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
        if source.suffix.casefold() not in SUFFIXES:
            raise ValueError(f"{source}: use one of {', '.join(sorted(SUFFIXES))}")
        if not source.is_file():
            raise ValueError(f"{source}: no such image file")
    identity = identity or secrets.token_hex(6)
    if not IDENTITY.fullmatch(identity):
        raise ValueError("Invalid image ID.")
    folder.mkdir(mode=0o700 if private else 0o777, parents=True, exist_ok=True)
    draft = folder / (DRAFT_PREFIX + identity)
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


def records(root: Path, *, include_removed: bool = False,
            unavailable: set[str] | None = None, unreadable: set[str] | None = None) -> list[ImageRecord]:
    """Read registered images in order. Report unreadable records and skip them."""
    folder = images_root(root)
    found: list[ImageRecord] = []
    try:
        with os.scandir(folder) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
    except FileNotFoundError:
        return found
    except OSError:
        if unavailable is None:
            raise
        unavailable.add('image records')
        return found
    for entry in entries:
        try:
            if IDENTITY.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                picture = Path(entry.path)
                if include_removed or not is_removed(picture):
                    found.append(read_record(picture))
        except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            print(f"review-links images: {error}", file=sys.stderr)
            if unreadable is not None and not isinstance(error, FileNotFoundError):
                unreadable.add(entry.name)
            if unavailable is not None:
                unavailable.add(f'image {entry.name}')
    # A new image goes to the end, so the cards above it keep their places.
    return sorted(found, key=lambda record: record["registered_at"])
