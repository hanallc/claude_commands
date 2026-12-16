"""Read Nate's words from typed turns and saved records."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path
import re

from scripts.production import list_records
from scripts.lib import transcripts
from scripts.lib.showrunner_state import state_root
from scripts.production import record_store, staff, transcript_quotes, update_registration
from scripts.production.nate_turns import NateWords
from scripts.production.transcript_quotes import (
    UNRECORDED_QUOTE as UNRECORDED_QUOTE,
    transcript_words as transcript_words,
    unrecorded_quotes as unrecorded_quotes,
)
from scripts.review_links import review_events


def list_words(path: Path, keeper: staff.StaffId) -> Iterator[NateWords]:
    item = list_records.load(keeper, path.stem)
    for event in item.log:
        if isinstance(event, list_records.ImageAnswerChange):
            yield NateWords(event.what, event.time)
        elif (list_records.is_page_source(event.source) and isinstance(event.what, list_records.PageFeedback)
                and event.what.action == "tell" and event.what.state == "sent"):
            yield NateWords(event.what.words, event.time)
    for question in item.questions:
        answer = question.answer
        if answer is None:
            continue
        events = [event for event in item.log if isinstance(event.what, list_records.QuestionAnswered)
                  and event.what.question_id == question.question_id]
        if len(events) == 1 and events[0].source == "nate":
            yield NateWords(answer.text, datetime.fromisoformat(answer.answered_at))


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


def source_words(path: Path, *, refresh_queued: bool = True) -> Iterator[NateWords]:
    if transcripts.uncompressed_path(path).suffix == ".jsonl":
        yield from transcript_words(path, refresh_queued=refresh_queued)
        return
    if path.suffix != ".md" or path.is_symlink() or not path.is_file():
        return
    source = path.resolve()
    root = state_root().resolve()
    if source.is_relative_to(root):
        parts = source.relative_to(root).parts
        if len(parts) == 3 and parts[1] == "list" and re.fullmatch(r"L[1-9][0-9]*", source.stem):
            yield from list_words(source, staff.StaffId(parts[0]))
            return
    if source.name.startswith("question-"):
        owner = source.parent.parent.name if source.parent.parent.parent == root else ""
        yield from question_answers(source, owner)


def verified_times(path: Path, quotes: set[str], *, refresh_queued: bool = True) -> dict[str, datetime]:
    """Return the time of the latest match for each complete quote."""
    try:
        return transcript_quotes.verified_times(source_words(path, refresh_queued=refresh_queued), quotes)
    except (update_registration.InputError, update_registration.RegistrationFailure):
        return {}


def verified_dates(path: Path, quotes: set[str]) -> dict[str, date]:
    """Return the source date of the latest match for each complete quote."""
    return {quote: moment.date() for quote, moment in verified_times(path, quotes).items()}
