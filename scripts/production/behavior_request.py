"""Read Nate's words from typed turns and saved records."""
from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
import json
from pathlib import Path
import re
import subprocess
from typing import cast

from scripts.lib import prompt_ledger, transcripts
from scripts.lib.showrunner_state import state_root
from scripts.production import prompt_record, record_store, staff, the_list, update_registration
from scripts.production.nate_turns import NateWords, queued_turn, typed_turn
from scripts.review_links import review_events


# Keep initials, common abbreviations, and ellipses within a sentence.
SENTENCE_END = re.compile(
    r"(?:(?<=[!?])|(?<=\.)(?<!\.\.)(?<!\b[a-z]\.)(?<!\b(?:mr|ms|dr|st|vs)\.)(?<!\b(?:mrs|etc)\.))\s+",
    re.IGNORECASE,
)


def complete_quotes(text: str, normalized_quotes: dict[str, str]) -> Iterator[str]:
    """Match quotes across consecutive lines or sentences."""
    segments = [segment for line in text.splitlines() for part in SENTENCE_END.split(line)
                if (segment := " ".join(part.split()))]
    starts: list[int] = []
    ends: set[int] = set()
    start = 0
    for segment in segments:
        starts.append(start)
        end = start + len(segment)
        ends.add(end)
        start = end + 1
    words = " ".join(segments)
    for original, quote in normalized_quotes.items():
        if any(start + len(quote) in ends and words.startswith(quote, start) for start in starts):
            yield original


def _current_record() -> prompt_ledger.Index:
    # During the one import the record has no start; its lines come when the import ends.
    prompt_record.wait_for_import(prompt_ledger.directory())
    return prompt_ledger.Index.current()


def _transcript_turns(path: Path, *, refresh_queued: bool) -> Iterator[tuple[NateWords, bool]]:
    """Yield each prompt Nate typed with whether it counts: a typed turn counts only with a prompt record line."""
    source = transcripts.transcript_source(path).resolve()
    if not transcripts.in_account_projects(source):
        return
    if not source.is_file():
        return
    session_id = transcripts.uncompressed_path(source).stem
    record: prompt_ledger.Index | None = None
    refreshed = False
    with transcripts.open_transcript(source) as stream:
        for line in stream:
            try:
                row = cast(object, json.loads(line))
            except (ValueError, UnicodeError):
                continue
            # One transcript row alone can be written by any agent; a record line shows that nate typed it.
            for words in typed_turn(row):
                record = record or _current_record()
                yield words, record.has(session_id, words.text, words.time)
            for words in queued_turn(row):
                record = record or _current_record()
                if refresh_queued and not refreshed and not record.has(session_id, words.text, words.time):
                    # The Stop hook adds queued lines at the end of a turn; a quote from this turn needs them now.
                    prompt_record.record_queued(source)
                    record, refreshed = prompt_ledger.Index.current(), True
                yield words, record.has(session_id, words.text, words.time)


def transcript_words(path: Path, *, refresh_queued: bool = True) -> Iterator[NateWords]:
    yield from (words for words, counts in _transcript_turns(path, refresh_queued=refresh_queued) if counts)


UNRECORDED_QUOTE = ("The session record has Nate's quote, but the prompt record has no line for it. "
              "The quote is older than the prompt record. Ask Nate to type the words again.")


def unrecorded_quotes(path: Path, quotes: set[str], *, refresh_queued: bool = True) -> set[str]:
    """Select the refusal text after verified_times finds no match."""
    if transcripts.uncompressed_path(path).suffix != ".jsonl":
        return set()
    normalized = {quote: " ".join(quote.split()) for quote in quotes}
    found: set[str] = set()
    try:
        for words, counts in _transcript_turns(path, refresh_queued=refresh_queued):
            if not counts:
                found.update(complete_quotes(words.text, normalized))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError):
        return set()
    return found


def list_words(path: Path, keeper: staff.StaffId) -> Iterator[NateWords]:
    item = the_list.load(keeper, path.stem)
    for event in item.log:
        if isinstance(event, the_list.ImageAnswerChange):
            yield NateWords(event.what, event.time)
        elif (the_list.is_page_source(event.source) and isinstance(event.what, the_list.PageFeedback)
                and event.what.action == "tell" and event.what.state == "sent"):
            yield NateWords(event.what.words, event.time)
    for question in item.questions:
        answer = question.answer
        if answer is None:
            continue
        events = [event for event in item.log if isinstance(event.what, the_list.QuestionAnswered)
                  and event.what.question_id == question.question_id]
        if len(events) == 1 and events[0].source == "nate":
            yield NateWords(answer.text, datetime.fromisoformat(answer.answered_at))


def question_answers(path: Path, legacy_owner: str) -> Iterator[NateWords]:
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
    normalized = {quote: " ".join(quote.split()) for quote in quotes}
    found: dict[str, datetime] = {}
    try:
        for words in source_words(path, refresh_queued=refresh_queued):
            if words.time.utcoffset() is None:
                continue
            for quote in complete_quotes(words.text, normalized):
                if quote not in found or words.time > found[quote]:
                    found[quote] = words.time
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.CalledProcessError,
            update_registration.InputError, update_registration.RegistrationFailure):
        return {}
    return found


def verified_dates(path: Path, quotes: set[str]) -> dict[str, date]:
    """Return the source date of the latest match for each complete quote."""
    return {quote: moment.date() for quote, moment in verified_times(path, quotes).items()}
