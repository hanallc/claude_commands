"""nate's typed yes for one removal kind (List 6245).

A producer shows nate the list line of a kind in its tab, and nate types yes there. `sweep.py approve --words` saves
a yes record. The record alone proves nothing. The approve command and each later removal check use these rules:

1. The transcript is in the project folder of a producer's worktree. A unit, showrunner or subagent does not count.
2. The whole prompt equals the recorded words at the recorded time, and the prompt record holds it as typed by nate.
3. The words are a plain yes: only the words in `YES_WORDS` and `OTHER_WORDS` (`plain_yes_problem`).
4. The last producer text before the yes must show the list mark (`last_text`). The previous human turn ends the search.
   Each human user row uses `sentAtMs` when present, even without `promptSource`. Otherwise, a queued prompt uses
   the newest matching `enqueue` row. All turns with the same delivery time must agree on one valid time of typing.

The record holds the list rows, so a changed list or a changed record approves nothing. It also holds the byte range
of the producer's text and the yes, because a producer transcript can have more than 1 GB.

This check stops a fault and a wrong record. A program that types into the producer's terminal can forge a yes.
Only the root record of `sudo sweep.py approve` stops that.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import chain
import json
from operator import itemgetter
from pathlib import Path
import re
import subprocess
import sys
from typing import cast

from scripts.lib import removal_approval, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.process_failure import failure_detail
from scripts.lib.removal_approval import RemovalKind
from scripts.lib.transcripts import WHOLE_FILE, ByteRange
from scripts.message import send_budget, session_send
from scripts.production import duty_alert, staff, transcript_quotes
from scripts.production.nate_turns import (
    QueuedNateWords, TranscriptPrompt, absorbed_command, human_queue_attachment, human_user_prompt, queued_turn, row_time,
    typed_turn,
)
from scripts.review_links import public_yes
from scripts.review_links.public_yes import YesRefused
from scripts.worktree import worktree_links

# nate's yes starts with one of these words, and all its later words are in OTHER_WORDS.
YES_WORDS = frozenset(("yes", "ok", "okay", "approve", "approved"))
OTHER_WORDS = frozenset(("for", "sure", "to", "all", "that's", "thats", "it's", "fine", "good", "please", "delete", "remove",
                         "them", "it", "go", "ahead", "recommended", "thanks"))


@dataclass(frozen=True)
class ShownList:
    """The rows of one kind in one removal list, as the producer shows them to nate."""

    kind: RemovalKind
    report: str
    rows: tuple[str, ...]

    @property
    def digest(self) -> str:
        return removal_approval.list_digest(self.rows)

    @property
    def mark(self) -> str:
        return removal_approval.list_mark(self.kind, self.digest)


@dataclass(frozen=True)
class YesRecord:
    """A pointer to nate's yes for one list. Only evidence_fault decides if it counts."""

    shown: ShownList
    words: str
    time: datetime
    session: str
    producer: staff.StaffId
    place: ByteRange

    def save(self) -> Path:
        path = removal_approval.yes_path(self.shown.kind)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fields = {"kind": self.shown.kind.value, "words": self.words, "time": self.time.isoformat(),
                  "session": self.session, "producer": self.producer,
                  "transcript_bytes": [self.place.start, self.place.end], "report": self.shown.report,
                  "first_run_sha256": self.shown.digest, "rows": self.shown.rows}
        write_text_atomic(path, json.dumps(fields, indent=2) + "\n", new_file_mode=0o600)
        return path


def read_record(kind: RemovalKind) -> YesRecord:
    """Read the yes record of the kind. A record that does not agree with itself raises an error."""
    path = removal_approval.yes_path(kind)
    info = path.stat()
    return _parsed_record(kind, path, (info.st_ino, info.st_mtime_ns, info.st_size))


@lru_cache(maxsize=64)
def _parsed_record(kind: RemovalKind, path: Path, _version: tuple[int, int, int]) -> YesRecord:
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    fields = cast(dict[str, object], value) if isinstance(value, dict) else {}
    match fields:
        case {"kind": str(name), "words": str(words), "time": str(time), "session": str(session),
              "producer": str(producer), "transcript_bytes": [int(start), int(end)], "report": str(report),
              "first_run_sha256": str(digest)}:
            pass
        case _:
            raise YesRefused("a field is missing or has a wrong type")
    rows = fields.get("rows")
    if not isinstance(rows, list):
        raise YesRefused("it has no list rows")
    entries = cast(list[object], rows)
    if name != kind.value:
        raise YesRefused(f"it is for the kind {name!r}")
    lines = tuple(row for row in entries if isinstance(row, str))
    shown = ShownList(kind, report, lines)
    if len(lines) != len(entries) or shown.digest != digest:
        raise YesRefused("its rows do not agree with its first_run_sha256")
    moment = datetime.fromisoformat(time)
    if moment.utcoffset() is None or not 0 <= start < end:
        raise YesRefused("its time or its transcript_bytes are not valid")
    return YesRecord(shown, words, moment, session, staff.StaffId(producer), ByteRange(start, end))


def yes_time(kind: RemovalKind) -> datetime:
    return read_record(kind).time


def yes_fault(kind: RemovalKind) -> str:
    return evidence_fault(read_record(kind))


@lru_cache(maxsize=64)
def evidence_fault(record: YesRecord) -> str:
    """Why the transcript does not prove the record. An empty string means that nate typed this yes for this list.

    One process checks a record one time.
    """
    def recorded(prompt: TranscriptPrompt) -> bool:
        return prompt.full_text == record.words and prompt.time == record.time

    try:
        source = producer_transcript(record.session).source
        try:
            _ = find_yes(source, (record.shown,), recorded, part=record.place)
        except (YesRefused, OSError, ValueError, subprocess.SubprocessError):
            # A changed file can hold the same rows in another place.
            _ = find_yes(source, (record.shown,), recorded)
    except Exception as error:
        # The caller is a sweep. Each fault keeps the kind off and lets the sweep continue.
        return " ".join(str(error).split()) or type(error).__name__
    return ""


@dataclass(frozen=True)
class ProducerTranscript:
    source: Path
    producer: staff.StaffId


def producer_transcript(session: str) -> ProducerTranscript:
    """Find the transcript of the session in the project folder of a producer's worktree."""
    source = transcripts.transcript_source(public_yes.transcript_path(session)).resolve()
    record = staff.snapshot()
    member = record.by_current_session(session)
    if member is None or member.kind == "producer":
        for row in staff.active(record, "producer"):
            if (isinstance(row.worktree, staff.PresentWorktree)
                    and source.parent.name == worktree_links.project_folder(row.worktree.path)):
                return ProducerTranscript(source, row.id)
    raise YesRefused(f"The session {session} is not in the tab of a producer.")


def find_yes(source: Path, shown: Sequence[ShownList], wanted: Callable[[TranscriptPrompt], bool], *,
             part: ByteRange = WHOLE_FILE, refresh_queued: bool = False) -> TranscriptPrompt:
    """Give the newest wanted prompt that is nate's yes for each list, or raise YesRefused."""
    recorded = tuple(transcript_quotes.recorded_prompts(source, refresh_queued=refresh_queued, part=part))
    turns = turn_times(source, part)
    by_delivery: dict[datetime, datetime | None] = {}
    for turn in turns:
        if by_delivery.setdefault(turn.delivered, turn.typed) != turn.typed:
            by_delivery[turn.delivered] = None
    found: list[tuple[TranscriptPrompt, bool]] = []
    for prompt in recorded:
        moment = by_delivery.get(prompt.time, prompt.time)
        candidate = replace(prompt, time=moment or prompt.time)
        if wanted(candidate):
            found.append((candidate, moment is not None))
    found.sort(key=lambda entry: entry[0].time, reverse=True)
    if not found:
        raise YesRefused("The transcript has no prompt that nate typed with these words.")
    texts = tuple(public_yes.assistant_texts(source, part))
    typed = [turn.typed or turn.delivered for turn in turns]
    problems: list[str] = []
    for prompt, known_time in found:
        if not known_time:
            problems.append("The yes waited in the queue, and no row shows when nate typed it: nate must type the yes again.")
            continue
        previous = max((moment for moment in typed if moment < prompt.time), default=None)
        seen = [(moment, text) for moment, text in texts
                if moment < prompt.time and (previous is None or moment > previous)]
        if not (problem := yes_problem(prompt, last_text(seen), shown)):
            return prompt
        problems.append(problem)
    raise YesRefused(problems[0])


def last_text(texts: Sequence[tuple[datetime, str]]) -> str:
    """Give the last text in time, and then in the file. A text that is empty or only a dash does not count."""
    said = [(moment, text) for moment, text in texts if text.strip() not in ("", "—")]
    return max(reversed(said), key=itemgetter(0))[1] if said else ""


_EPOCH = datetime.fromtimestamp(0, UTC)


def _sent_time(sent: object, delivered: datetime) -> datetime | None:
    """Accept only whole Unix milliseconds from the epoch through delivery."""
    if type(sent) is int and 0 <= sent <= (delivered - _EPOCH) // timedelta(milliseconds=1):
        return _EPOCH + timedelta(milliseconds=sent)
    return None


@dataclass(frozen=True)
class _Turn:
    delivered: datetime
    typed: datetime | None


def turn_times(source: Path, part: ByteRange) -> list[_Turn]:
    """Keep one turn per row, even when several rows have the same delivery time.

    Each human user row uses `sentAtMs` when present, regardless of `promptSource`.
    Each delivery consumes the newest matching `enqueue` row. Only queued prompts without `sentAtMs`
    use that row for the time of typing. Commands and pastes without `sentAtMs` keep their row time.
    None means the time of typing is missing or invalid.
    """
    turns: list[_Turn] = []
    waiting: dict[str, list[datetime]] = {}

    def take(words: str, end: datetime) -> datetime | None:
        """Use the newest queue row with these words one time."""
        times = waiting.get(words.strip(), [])
        if newest := max((moment for moment in times if moment <= end), default=None):
            times.remove(newest)
        return newest

    for line in transcripts.transcript_lines(source, offset=part.start, end=part.end):
        if b'"human"' not in line and b'"queue-operation"' not in line:
            continue
        if (row := transcripts.transcript_fields(line)) is None:
            continue
        if row.get("type") == "queue-operation":
            words, moment = row.get("content"), row_time(row)
            if isinstance(words, str) and moment:
                if row.get("operation") == "enqueue":
                    waiting.setdefault(words.strip(), []).append(moment)
                else:
                    _ = take(words, moment)
            continue
        turn = row if human_user_prompt(row) else human_queue_attachment(row)
        if turn is None or not (moment := row_time(turn) or row_time(row)):
            continue
        typed: datetime | None = moment
        for prompt in typed_turn(row):
            queued = take(prompt.full_text, moment)
            if row.get("promptSource") == "queued":
                typed = queued
        if turn is row and "sentAtMs" in row:
            typed = _sent_time(row["sentAtMs"], moment)
        turns.append(_Turn(moment, typed))
    return turns


def yes_problem(prompt: TranscriptPrompt, last: str, shown: Sequence[ShownList]) -> str:
    """Why the prompt is not a clear yes for each list in the last text that nate saw."""
    if prompt.text != prompt.full_text:
        return "The prompt holds more than the words that nate typed."
    if problem := plain_yes_problem(prompt.text):
        return problem
    if absent := [item.mark for item in shown if item.mark not in last]:
        return (f"The last text before the yes does not show {', '.join(absent)}. "
                + "Show nate each list line again in one text and ask again.")
    return ""


def plain_yes_problem(text: str) -> str:
    """Why the text is not a plain yes. It names at most three words, each cut short."""
    words = re.sub(r"[.,()\[\]{}]", " ", text.lower().replace("’", "'")).split()
    wrong = [word for index, word in enumerate(words) if word not in (OTHER_WORDS if index else YES_WORDS)]
    if words and not wrong:
        return ""
    named = ", ".join([repr(word[:20]) for word in wrong[:3]] + ["..."] * (len(wrong) > 3)) or "no word"
    return f"The words are not a plain yes: {named}. Ask nate for a plain yes."


def yes_place(source: Path, prompt: TranscriptPrompt, shown: Sequence[ShownList]) -> ByteRange:
    """Give the lines from the last text before the yes, which shows each list, to the last row that proves the yes."""
    marks = [item.mark for item in shown]
    first = marks[0].encode()
    delivered = {turn.delivered for turn in turn_times(source, WHOLE_FILE) if turn.typed == prompt.time}
    lists: list[tuple[datetime, ByteRange]] = []
    proof: list[ByteRange] = []
    absorbed: dict[str, ByteRange] = {}
    commands: set[str] = set()
    end = 0
    for line in transcripts.transcript_lines(source):
        start, end = end, end + len(line)
        here = ByteRange(start, end)
        # Most lines hold no mark and no prompt. The byte search costs less than a JSON read of each line.
        if first in line:
            lists.extend((moment, here) for moment, text in public_yes.line_texts(line)
                         if moment < prompt.time and all(mark in text for mark in marks))
        if b'"human"' not in line and b'"queue-operation"' not in line:
            continue
        if (row := transcripts.transcript_fields(line)) is None:
            continue
        if command := absorbed_command(row):
            absorbed[command] = here
        if row.get("operation") == "enqueue" and row_time(row) == prompt.time:
            proof.append(here)
        for words in chain(typed_turn(row), queued_turn(row)):
            if words.time in delivered and words.full_text == prompt.full_text:
                proof.append(here)
                if isinstance(words, QueuedNateWords):
                    commands.add(words.source_uuid)
    parts = [max(reversed(lists), key=itemgetter(0))[1], *proof,
             *(absorbed[command] for command in commands if command in absorbed)]
    return ByteRange(min(part.start for part in parts), max(part.end for part in parts))


def approve(session: str, words: str, shown: Sequence[ShownList]) -> list[Path]:
    """Save a yes record for each list, after the check of every list. One fault saves no record."""
    spoken = words.strip()
    transcript = producer_transcript(session)
    # nate can type the yes while the producer works. The prompt record gets that prompt here.
    prompt = find_yes(transcript.source, shown, lambda found: found.full_text.strip() == spoken, refresh_queued=True)
    for item in shown:
        if prompt.time <= removal_approval.stopped_at(item.kind):
            raise YesRefused(f"A person stopped {item.kind.value} after this yes.")
    place = yes_place(transcript.source, prompt, shown)
    saved: list[Path] = []
    try:
        for item in shown:
            # A save can fail after the new record is in place.
            saved.append(removal_approval.yes_path(item.kind))
            _ = YesRecord(item, prompt.full_text, prompt.time, session, transcript.producer, place).save()
    except BaseException:
        for path in saved:
            with suppress(IsADirectoryError):
                path.unlink(missing_ok=True)
        raise
    return saved


def report_broken() -> None:
    """Print each yes record that does not count now, and tell its producer one time for each new fault."""
    for kind in RemovalKind:
        told = removal_approval.yes_path(kind).with_suffix(".told")
        state = removal_approval.approval(kind)
        try:
            if not isinstance(state, removal_approval.BrokenYes):
                told.unlink(missing_ok=True)
                continue
            print(f"lint sweep: {state.reason}")
            if told.is_file() and told.read_text(encoding="utf-8") == state.reason:
                continue
            _tell_producer(kind, state)
            write_text_atomic(told, state.reason, new_file_mode=0o600)
        except (OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused) as error:
            print(f"lint sweep: notice failed for {kind.value}: {' '.join(str(error).split())}", file=sys.stderr)


def _tell_producer(kind: RemovalKind, state: removal_approval.BrokenYes) -> None:
    recipient = _recorder(kind)
    text = (f"The cleanup of {kind.words} is off. {state.reason}. Show nate the list line again "
            + f"(sweep.py first-run {kind.value}) and record the new yes, or stop the kind (sweep.py stop {kind.value}).")
    sent = subprocess.run(
        session_send.send_argv("--to", recipient.address, "--from", "sweep", "--text", recipient.message(text),
                               urgent=False),
        capture_output=True, text=True, check=False, timeout=send_budget.seconds())
    if sent.returncode not in (0, 1):
        raise OSError(failure_detail(sent))


def _recorder(kind: RemovalKind) -> duty_alert.Recipient:
    """Find the producer who recorded the yes. An unreadable record goes to the holder of the sweep alerts."""
    record = staff.snapshot()
    try:
        producer = read_record(kind).producer
    except (YesRefused, OSError, ValueError):
        pass
    else:
        if any(row.id == producer for row in staff.active(record, "producer")):
            return duty_alert.Recipient(producer)
    return duty_alert.recipient(staff.Duty.BUILD_FOLDER_SWEEP_ALERTS, record)
