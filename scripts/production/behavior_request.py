"""Read Nate's words from typed turns and saved records."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime
import json
from pathlib import Path
import re
import subprocess
from typing import cast

from scripts.agents import catch_up
from scripts.lib import prompt_ledger, transcripts
from scripts.lib.showrunner_state import state_root
from scripts.production import record_store, staff, the_list, update_registration
from scripts.review_links import review_events


@dataclass(frozen=True)
class NateWords:
    text: str
    time: datetime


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


# Exclude rows with these flags or keys.
NOT_TYPED_FLAGS = ("isSidechain", "isMeta", "isCompactSummary", "isSynthetic", "isVisibleInTranscriptOnly")
NOT_TYPED_KEYS = frozenset({"source", "sourceToolAssistantUUID", "sourceToolUseID", "toolUseResult",
                            "turnCompanion", "pastedContents"})
# The fields Claude Code writes in a queued_command attachment for a prompt typed during a turn.
QUEUED_PROMPT_FIELDS = frozenset({"type", "prompt", "source_uuid", "delivery_id", "commandMode", "origin",
                                  "timestamp", "humanTurn", "imagePasteIds", "inlinedImagePaths"})


def _not_typed(fields: dict[str, object]) -> bool:
    return any(fields.get(key) for key in NOT_TYPED_FLAGS) or not fields.keys().isdisjoint(NOT_TYPED_KEYS)


def typed_turn(row: object) -> Iterator[NateWords]:
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    if (fields.get("type") != "user" or fields.get("origin") != {"kind": "human"}
            or fields.get("turnOrigin") != "human" or fields.get("promptSource") not in ("typed", "queued")
            or _not_typed(fields)):
        return
    message = fields.get("message")
    moment = _zoned_timestamp(fields.get("timestamp"))
    if not isinstance(message, dict) or moment is None:
        return
    message = cast(dict[str, object], message)
    if message.get("role") != "user" or "source" in message:
        return
    yield from _prompt_words(message.get("content"), moment)


def queued_turn(row: object) -> Iterator[NateWords]:
    """Read a prompt Nate typed while the session worked.

    Claude Code writes it only as a queued_command attachment. A peer message has
    origin kind peer and isMeta, and a task result has kind task-notification, so
    neither has origin kind human with humanTurn true.
    """
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    attachment = fields.get("attachment")
    if fields.get("type") != "attachment" or not isinstance(attachment, dict) or _not_typed(fields):
        return
    attachment = cast(dict[str, object], attachment)
    if (attachment.get("type") != "queued_command" or attachment.get("origin") != {"kind": "human"}
            or attachment.get("humanTurn") is not True or attachment.get("commandMode") != "prompt"
            or attachment.keys() - QUEUED_PROMPT_FIELDS):
        return
    row_time = _zoned_timestamp(fields.get("timestamp"))
    if row_time is None:
        return
    moment = _zoned_timestamp(attachment["timestamp"]) if "timestamp" in attachment else row_time
    if moment is None:
        return
    prompt = attachment.get("prompt")
    # Claude Code includes a delivery ID when it queues a prompt with parts.
    delivery_id = attachment.get("delivery_id")
    if isinstance(prompt, str) or (isinstance(delivery_id, str) and delivery_id):
        yield from _prompt_words(prompt, moment)


def _zoned_timestamp(stamp: object) -> datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def _prompt_words(content: object, moment: datetime) -> Iterator[NateWords]:
    if isinstance(content, str):
        words = content
    elif isinstance(content, list):
        parts: list[str] = []
        for part in cast(list[object], content):
            if not isinstance(part, dict):
                return
            fields = cast(dict[str, object], part)
            match fields:
                case {"type": "text", "text": str(text)} if len(fields) == 2:
                    parts.append(text)
                case {"type": "image", "source": dict()} if len(fields) == 2:
                    continue
                case _:
                    return
        words = "\n".join(parts)
    else:
        return
    if (re.search(rf"<(?:pasted_content|{catch_up.GENERATED_TAGS})(?:\s|>)", words, flags=re.I)
            or words.lstrip().startswith(catch_up.GENERATED_PREFIXES)):
        return
    yield NateWords(words, moment)


def _transcript_turns(path: Path) -> Iterator[tuple[NateWords, bool]]:
    """Yield each prompt Nate typed with whether it counts: a typed turn counts only with a prompt record line."""
    source = transcripts.transcript_source(path).resolve()
    if not transcripts.in_account_projects(source):
        return
    if not source.is_file():
        return
    session_id = transcripts.uncompressed_path(source).stem
    record: prompt_ledger.Index | None = None
    with transcripts.open_transcript(source) as stream:
        for line in stream:
            try:
                row = cast(object, json.loads(line))
            except (ValueError, UnicodeError):
                continue
            # One transcript row alone can be written by any agent; the hook line shows that nate typed it.
            for words in typed_turn(row):
                record = record or prompt_ledger.Index.current()
                yield words, record.has(session_id, words.text, words.time)
            yield from ((words, True) for words in queued_turn(row))


def transcript_words(path: Path) -> Iterator[NateWords]:
    yield from (words for words, counts in _transcript_turns(path) if counts)


UNRECORDED_QUOTE = ("The session record has Nate's quote, but the prompt record has no line for it. "
              "The quote is older than the prompt record. Ask Nate to type the words again.")


def unrecorded_quotes(path: Path, quotes: set[str]) -> set[str]:
    """Return the quotes in a typed turn that has no prompt record line; call it after verified_dates refuses."""
    if transcripts.uncompressed_path(path).suffix != ".jsonl":
        return set()
    normalized = {quote: " ".join(quote.split()) for quote in quotes}
    found: set[str] = set()
    try:
        for words, counts in _transcript_turns(path):
            if not counts:
                found.update(complete_quotes(words.text, normalized))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.CalledProcessError):
        return set()
    return found


def list_words(path: Path, keeper: staff.StaffId) -> Iterator[NateWords]:
    item = the_list.load(keeper, path.stem)
    for event in item.log:
        feedback = event.what
        if (the_list.is_page_source(event.source) and isinstance(feedback, the_list.PageFeedback)
                and feedback.action == "tell" and feedback.state == "sent"):
            yield NateWords(feedback.words, event.time)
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


def source_words(path: Path) -> Iterator[NateWords]:
    if transcripts.uncompressed_path(path).suffix == ".jsonl":
        yield from transcript_words(path)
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


def verified_dates(path: Path, quotes: set[str]) -> dict[str, date]:
    """Return the source date of the latest match for each complete quote."""
    normalized = {quote: " ".join(quote.split()) for quote in quotes}
    found: dict[str, datetime] = {}
    try:
        for words in source_words(path):
            if words.time.utcoffset() is None:
                continue
            for quote in complete_quotes(words.text, normalized):
                if quote not in found or words.time > found[quote]:
                    found[quote] = words.time
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.CalledProcessError,
            update_registration.InputError, update_registration.RegistrationFailure):
        return {}
    return {quote: moment.date() for quote, moment in found.items()}
