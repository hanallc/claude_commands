"""Verify complete quotes against the transcript and prompt record."""
from __future__ import annotations

from collections.abc import Generator, Iterable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
import json
from pathlib import Path
import re
import subprocess
from typing import cast

from scripts.lib import prompt_ledger, transcripts
from scripts.production import prompt_record
from scripts.production.nate_turns import NateWords, QueuedNateWords, TranscriptPrompt, transcript_prompts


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


def _transcript_rows(lines: Iterable[bytes]) -> Iterator[object]:
    for line in lines:
        try:
            yield cast(object, json.loads(line))
        except (ValueError, UnicodeError):
            continue


@contextmanager
def _open_lines(source: Path, part: transcripts.ByteRange) -> Generator[Iterable[bytes]]:
    """Open the whole transcript, or read only the lines of one byte range."""
    if part == transcripts.WHOLE_FILE:
        with transcripts.open_transcript(source) as stream:
            yield stream
        return
    with closing(transcripts.transcript_lines(source, offset=part.start, end=part.end)) as lines:
        yield lines


def _transcript_turns(path: Path, *, refresh_queued: bool,
                      part: transcripts.ByteRange = transcripts.WHOLE_FILE) -> Iterator[tuple[TranscriptPrompt, bool]]:
    """Check each typed or delivered queued prompt against the prompt record."""
    source = transcripts.transcript_source(path).resolve()
    if not transcripts.in_account_projects(source):
        return
    if not source.is_file():
        return
    session_id = transcripts.uncompressed_path(source).stem
    record: prompt_ledger.Index | None = None
    refreshed = False
    with _open_lines(source, part) as lines:
        for prompt in transcript_prompts(_transcript_rows(lines), all_ages=False):
            record = record or _current_record()
            recorded = record.has(session_id, prompt.full_text, prompt.time)
            if refresh_queued and not refreshed and not recorded and isinstance(prompt, QueuedNateWords):
                # The Stop hook can record the prompt later. Check for delivery now.
                prompt_record.record_queued(source)
                record, refreshed = prompt_ledger.Index.current(), True
                recorded = record.has(session_id, prompt.full_text, prompt.time)
            yield prompt, recorded


def recorded_prompts(path: Path, *, refresh_queued: bool,
                     part: transcripts.ByteRange = transcripts.WHOLE_FILE) -> Iterator[TranscriptPrompt]:
    """Give each prompt of nate that the prompt record holds, with its full text."""
    yield from (prompt for prompt, counts in _transcript_turns(path, refresh_queued=refresh_queued, part=part) if counts)


def transcript_words(path: Path, *, refresh_queued: bool = True) -> Iterator[NateWords]:
    yield from (NateWords(prompt.text, prompt.time) for prompt in recorded_prompts(path, refresh_queued=refresh_queued))


UNRECORDED_QUOTE = ("The session record has Nate's quote, but the prompt record has no line for it. "
              "The quote is older than the prompt record. Ask Nate to type the words again.")


def unrecorded_quotes(path: Path, quotes: set[str]) -> set[str]:
    """Select the refusal text after verified_times finds no match."""
    if transcripts.uncompressed_path(path).suffix != ".jsonl":
        return set()
    normalized = {quote: " ".join(quote.split()) for quote in quotes}
    found: set[str] = set()
    try:
        for words, counts in _transcript_turns(path, refresh_queued=True):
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
