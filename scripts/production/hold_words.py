"""Verify Nate's words for a Mac block, and show the saved words of a hold."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import TypedDict, cast


@dataclass(frozen=True)
class HoldWords:
    """Nate's verified words and their time in UTC."""

    quote: str
    source: Path
    said_at: datetime


@dataclass(frozen=True)
class WordsNotRecorded:
    """The hold has no record of Nate's words."""


class HoldWordsRefused(ValueError):
    """The source does not provide current proof of Nate's words."""


def display_time(instant: datetime, now: datetime) -> str:
    from scripts.lib.user_zone import user_zone

    zone = user_zone()
    local = instant.astimezone(zone)
    return local.strftime("%H:%M %Z" if local.date() == now.astimezone(zone).date() else "%Y-%m-%d %H:%M %Z")


def typed_hold_words(source: Path, quote: str, now: datetime) -> HoldWords:
    from scripts.lib import conf, transcripts
    from scripts.production import transcript_quotes

    if transcripts.uncompressed_path(source).suffix != ".jsonl":
        raise HoldWordsRefused("A hold needs Nate's typed words. To verify them, give the session record as --source.")
    quotes = {quote}
    turns = transcript_quotes.transcript_words(source, refresh_queued=False)
    verified = transcript_quotes.verified_times(turns, quotes).get(quote)
    if verified is None:
        if quote in transcript_quotes.unrecorded_quotes(source, quotes, refresh_queued=False):
            raise HoldWordsRefused(transcript_quotes.UNRECORDED_QUOTE)
        raise HoldWordsRefused("the source does not verify Nate's quote")
    said_at = verified.astimezone(timezone.utc)
    limit = conf.read("holds").whole("quote_max_age_hours")
    if now.astimezone(timezone.utc) - said_at > timedelta(hours=limit):
        raise HoldWordsRefused(
            f"Nate typed the words at {display_time(said_at, now)}, more than {limit} hours ago. "
            + "Ask Nate to type the words again."
        )
    return HoldWords(quote, source, said_at)


def words_line(words: HoldWords | WordsNotRecorded) -> str:
    if isinstance(words, WordsNotRecorded):
        return "nate's words: not recorded"
    quote = json.dumps(words.quote, ensure_ascii=False)
    return f"nate: {quote} ({display_time(words.said_at, datetime.now(timezone.utc))})"


def saved_words(words: HoldWords | WordsNotRecorded, *, prefix: str = "") -> str:
    """Include the separator only when the holder file has a quote."""
    return prefix + words_line(words) if isinstance(words, HoldWords) else ""


class HoldWordsRecord(TypedDict):
    quote: str
    source: str
    said_at: str


def words_record(words: HoldWords) -> HoldWordsRecord:
    return {"quote": words.quote, "source": str(words.source), "said_at": words.said_at.isoformat()}


def read_words(record: Mapping[str, object]) -> HoldWords | WordsNotRecorded:
    if "words" not in record:
        return WordsNotRecorded()
    raw = record["words"]
    if not isinstance(raw, dict):
        raise ValueError("invalid hold words")
    fields = cast(dict[str, object], raw)
    if fields.keys() != {"quote", "source", "said_at"}:
        raise ValueError("invalid hold words")
    quote, source, timestamp = fields["quote"], fields["source"], fields["said_at"]
    if not isinstance(quote, str) or not quote.strip() or not isinstance(source, str) or not source:
        raise ValueError("invalid hold words")
    if not isinstance(timestamp, str):
        raise ValueError("invalid hold words time")
    said_at = datetime.fromisoformat(timestamp)
    if said_at.utcoffset() is None:
        raise ValueError("hold words time needs an offset")
    try:
        utc_time = said_at.astimezone(timezone.utc)
    except OverflowError as error:
        raise ValueError("invalid hold words time") from error
    return HoldWords(quote, Path(source), utc_time)
