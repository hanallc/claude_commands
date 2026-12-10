"""Verify complete quotes against the transcript and prompt record."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
from typing import cast

from scripts.lib import prompt_ledger, transcripts
from scripts.production import prompt_record
from scripts.production.nate_turns import NateWords, queued_turn, typed_turn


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


def verified_times(turns: Iterable[NateWords], quotes: set[str]) -> dict[str, datetime]:
    """Return the time of the latest match for each complete quote."""
    normalized = {quote: " ".join(quote.split()) for quote in quotes}
    found: dict[str, datetime] = {}
    try:
        for words in turns:
            if words.time.utcoffset() is None:
                continue
            for quote in complete_quotes(words.text, normalized):
                if quote not in found or words.time > found[quote]:
                    found[quote] = words.time
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.CalledProcessError):
        return {}
    return found
