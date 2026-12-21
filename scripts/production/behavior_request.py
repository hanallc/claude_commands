"""Read Nate's words from typed turns and saved records."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from datetime import date, datetime
from pathlib import Path
import re

from scripts.production import list_records
from scripts.lib import transcripts
from scripts.lib.showrunner_state import state_root
from scripts.production import change_routing, record_store, staff, transcript_quotes, update_registration
from scripts.production.nate_turns import NateWords
from scripts.production.transcript_quotes import (
    UNRECORDED_QUOTE as UNRECORDED_QUOTE,
    transcript_words as transcript_words,
    unrecorded_quotes as unrecorded_quotes,
)
from scripts.review_links import image_store, review_events

LIST_ID = re.compile(r"L[1-9][0-9]*")
QUESTION_TEXT_FIELDS = ("text", "question", "reviewed")


def list_words(path: Path, keeper: staff.StaffId) -> Iterator[NateWords]:
    yield from (words for words, _shown in _list_answers(list_records.load(keeper, path.stem), lambda _key: ""))


def list_answers(path: Path, keeper: staff.StaffId) -> Iterator[tuple[NateWords, str]]:
    """Give each page answer on a List item with the text that it answers."""
    item = list_records.load(keeper, path.stem)
    pictures: list[image_store.ImageRecord] | None = None

    def picture_text(key: str) -> str:
        nonlocal pictures
        if pictures is None:
            pictures = [record for record in image_store.records(change_routing.review_root())
                        if record.get("list_item") == item.id and record.get("list_keeper", keeper) == keeper]
        return _answered_picture_text(pictures, key)

    yield from _list_answers(item, picture_text)


def _told_text(item: list_records.ListItem, told: int) -> str:
    """Give the item text that the Tell typed at log index told answers: a field changed after it gives no text.

    A producer changes the next step each day, so the present text can hold words that nate did not see.
    """
    changed = {field for event in item.log[told + 1:] if isinstance(event.what, list_records.FieldChange)
               for field in event.what.fields}
    shown = {"title": item.title, "description": item.description, "next_step": item.next_step,
             "needs_me_sentence": item.needs_me_sentence}
    return _joined(text for field, text in shown.items() if field not in changed)


def _typed_entry(item: list_records.ListItem, sent: list_records.PageFeedback) -> tuple[int, datetime] | None:
    """Give the index and time of the first log entry of this Tell request: the entry saved when nate typed."""
    for index, event in enumerate(item.log):
        if (list_records.is_page_source(event.source) and isinstance(event.what, list_records.PageFeedback)
                and event.what.key() == sent.key()):
            return index, event.time
    return None


def _list_answers(item: list_records.ListItem, picture_text: Callable[[str], str]) -> Iterator[tuple[NateWords, str]]:
    for event in item.log:
        if isinstance(event, list_records.ImageAnswerChange):
            # Legacy delivery messages include generated picture details.
            if re.match(rf"Image {image_store.IDENTITY.pattern}: ", event.what):
                yield NateWords(event.what, event.time), picture_text(event.key)
        elif (list_records.is_page_source(event.source) and isinstance(event.what, list_records.PageFeedback)
                and event.what.action == "tell" and event.what.state == "sent"
                and (typed := _typed_entry(item, event.what)) is not None):
            index, typed_at = typed
            yield NateWords(event.what.words, typed_at), _told_text(item, index)
    for question in item.questions:
        answer = question.answer
        if answer is None:
            continue
        events = [event for event in item.log if isinstance(event.what, list_records.QuestionAnswered)
                  and event.what.question_id == question.question_id]
        if len(events) == 1 and events[0].source == "nate":
            yield NateWords(answer.text, datetime.fromisoformat(answer.answered_at)), question.words


def _joined(texts: Iterable[str | None]) -> str:
    return "\n".join(text for text in texts if text)


def _answered_picture_text(pictures: Iterable[image_store.ImageRecord], key: str) -> str:
    """Give the texts of the picture whose saved answer has this key, or no text."""
    directory = change_routing.review_root() / image_store.IMAGES_FOLDER
    for record in pictures:
        try:
            attempts = image_store.read_answers(directory, record["id"])["attempts"]
        except (OSError, ValueError):
            continue
        if any(saved.partition("/")[0] == key for saved in attempts):
            return _joined((record["title"], *record["look_for"],
                            *(question["words"] for question in record.get("questions", []))))
    return ""


def question_answers(path: Path, legacy_owner: str) -> Iterator[NateWords]:
    # TEMPORARY: removed in List 2973 phase 4
    question = update_registration.read_question_record(path, legacy_owner)
    if not question.owner:
        return
    folders = record_store.known_folders(record_store.RecordKind.QUESTION, question.owner,
                                         strict=True, include_history=False)
    if path.parent not in {folder.resolve() for folder in (*folders, *record_store.archive_folders(folders))}:
        return
    events = review_events.decode(question.item.get("review_log", ""))
    for event in events:
        label, _, words = event.words.partition(": ")
        if event.who == "nate" and label.casefold() in ("answer", "feedback sent"):
            yield NateWords(words, event.time)


def is_session_record(path: Path) -> bool:
    return transcripts.uncompressed_path(path).suffix == ".jsonl"


def _saved_record(path: Path) -> Path | None:
    return None if path.suffix != ".md" or path.is_symlink() or not path.is_file() else path.resolve()


def _list_keeper(source: Path) -> staff.StaffId | None:
    root = state_root().resolve()
    if not source.is_relative_to(root):
        return None
    parts = source.relative_to(root).parts
    if len(parts) == 3 and parts[1] == "list" and LIST_ID.fullmatch(source.stem):
        return staff.StaffId(parts[0])
    return None


def _question_owner(source: Path) -> str:
    return source.parent.parent.name if source.parent.parent.parent == state_root().resolve() else ""


def source_words(path: Path, *, refresh_queued: bool = True) -> Iterator[NateWords]:
    if is_session_record(path):
        yield from transcript_words(path, refresh_queued=refresh_queued)
        return
    if (source := _saved_record(path)) is None:
        return
    if (keeper := _list_keeper(source)) is not None:
        yield from list_words(source, keeper)
    elif source.name.startswith("question-"):
        yield from question_answers(source, _question_owner(source))


def staff_question_path(source_key: str) -> Path | None:
    """Find the saved staff question that a filed exchange names with its source key."""
    owner, _, name = source_key.removeprefix("question/").partition("/")
    if not source_key.startswith("question/") or not owner or not name.startswith("question-") or "/" in name:
        return None
    folders = record_store.known_folders(record_store.RecordKind.QUESTION, staff.StaffId(owner),
                                         strict=True, include_history=False)
    return next((path for folder in (*folders, *record_store.archive_folders(folders))
                 if (path := folder / name).is_file()), None)


def source_answers(path: Path) -> Iterator[tuple[NateWords, str]]:
    """Give each page answer in a saved record with the text that it answers."""
    if (source := _saved_record(path)) is None:
        return
    if (keeper := _list_keeper(source)) is not None:
        yield from list_answers(source, keeper)
    elif source.name.startswith("question-"):
        owner = _question_owner(source)
        fields = update_registration.read_question_record(source, owner).item
        shown = _joined(text for key in QUESTION_TEXT_FIELDS if isinstance(text := fields.get(key), str))
        yield from ((words, shown) for words in question_answers(source, owner))


def verified_times(path: Path, quotes: set[str], *, refresh_queued: bool = True) -> dict[str, datetime]:
    """Return the time of the latest match for each complete quote."""
    try:
        return transcript_quotes.verified_times(source_words(path, refresh_queued=refresh_queued), quotes)
    except (update_registration.InputError, update_registration.RegistrationFailure):
        return {}


def verified_dates(path: Path, quotes: set[str]) -> dict[str, date]:
    """Return the source date of the latest match for each complete quote."""
    return {quote: moment.date() for quote, moment in verified_times(path, quotes).items()}
