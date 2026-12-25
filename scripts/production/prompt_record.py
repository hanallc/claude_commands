"""Add queued and imported prompts to the prompt record (List 923).

A prompt that arrives while a session works waits in a queue. The prompt hook runs at its
submission and records who typed it. The conversation file shows its delivery.
`record_queued` checks each conversation file for newly delivered prompts after its last read.
It gives a prompt the mark of nate only when the prompt hook recorded it as typed.
`import_recent` runs once, at the first line of the prompt hook
after deploy: it adds the prompts of the last days, so nate types no older words again.
The import also sets the record start and the offset of each file.
"""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import json
import os
import pwd
import subprocess
import sys
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, NotRequired, TypedDict, cast

from scripts.lib import atomic_file, prompt_ledger, transcripts
from scripts.production.nate_turns import (
    QueuedNateWords, TranscriptPrompt, TypedCommandWords, absorbed_command, queued_turn, row_time, typed_turn,
)

STATE_NAME = ".queued.json"
IMPORT_LOCK_NAME = ".import.lock"
IMPORT_DAYS = 7


class QueueCheckpoint(TypedDict):
    oldest_attachment: NotRequired[int]
    removes_without_attachment: list[str]


class QueuedState(TypedDict):
    start: str
    offsets: dict[str, int]
    queues: NotRequired[dict[str, QueueCheckpoint]]


def _state(folder: Path) -> QueuedState | None:
    try:
        state = cast(QueuedState, json.loads((folder / STATE_NAME).read_text()))
        _ = datetime.fromisoformat(state["start"]), dict(state["offsets"])
        _ = dict(state.get("queues", {}))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return state


def _save(folder: Path, state: QueuedState) -> None:
    atomic_file.write_text_atomic(folder / STATE_NAME, json.dumps(state, sort_keys=True))


# Parse only rows that can hold a prompt or its delivery evidence.
TYPED_MARKER = b'"promptSource"'
QUEUE_MARKERS = (b'"queued_command"', b'"absorbed_mid_turn"')


def _rows(stream: BinaryIO, end: int, markers: tuple[bytes, ...]) -> Iterator[tuple[int, dict[str, object]]]:
    for raw in _complete_lines(stream, end):
        if not any(marker in raw for marker in markers):
            continue
        try:
            row = transcripts.transcript_fields(raw)
        except RecursionError:
            continue
        if row is not None:
            yield stream.tell() - len(raw), row


def _complete_lines(stream: BinaryIO, end: int) -> Iterator[bytes]:
    """Yield the whole lines from the stream position up to `end`; a last line without its newline stays out."""
    while stream.tell() < end:
        line = stream.readline(end - stream.tell())
        if not line.endswith(b"\n"):
            _ = stream.seek(stream.tell() - len(line))
            return
        yield line


class QueuedDeliveryScan:
    def __init__(self, removes_without_attachment: Iterable[str]) -> None:
        self.unmatched_removes: set[str] = set(removes_without_attachment)
        # The time of each delivery. A checkpoint keeps no times.
        self.absorbed: dict[str, datetime | None] = dict.fromkeys(self.unmatched_removes)
        self.attachments: set[str] = set()
        self.pending: dict[str, list[tuple[int, QueuedNateWords]]] = {}

    def delivered(self, row: dict[str, object], position: int) -> Iterator[QueuedNateWords]:
        if command := absorbed_command(row):
            self.absorbed[command] = row_time(row)
            if command not in self.attachments:
                self.unmatched_removes.add(command)
            for _, words in self.pending.pop(command, ()):
                yield words
            return
        attachment = row.get("attachment")
        if row.get("type") != "attachment" or not isinstance(attachment, dict):
            return
        fields = cast(dict[str, object], attachment)
        command = fields.get("source_uuid")
        if fields.get("type") != "queued_command" or not isinstance(command, str) or not command:
            return
        self.attachments.add(command)
        self.unmatched_removes.discard(command)
        for words in queued_turn(row):
            if command in self.absorbed:
                yield words
            else:
                self.pending.setdefault(command, []).append((position, words))

    def checkpoint(self) -> QueueCheckpoint:
        result = QueueCheckpoint(removes_without_attachment=sorted(self.unmatched_removes))
        if self.pending:
            result["oldest_attachment"] = min(attachments[0][0] for attachments in self.pending.values())
        return result


def _delivered_source(folder: Path, session: str, words: QueuedNateWords,
                      delivered: datetime | None) -> prompt_ledger.Source:
    """Read who typed a delivered prompt from the line of the prompt hook.

    Claude Code queues a prompt after its prompt hook ends, so the line is there before each reader.
    The hook runs in the session, so the reader needs no pane or script evidence.
    """
    until = delivered or datetime.now(UTC)
    match prompt_ledger.hook_source(folder, session, words.full_text, words.time, until):
        case "typed":
            return "queued"
        case "script":
            return "script"
        case None:
            return "unproved"


def record_queued(path: Path) -> None:
    """Record each queued prompt with new evidence that the model received it.

    Before the one import the record has no start, and this adds nothing.
    """
    source = transcripts.transcript_source(path).resolve()
    if source.suffix != ".jsonl" or not transcripts.in_account_projects(source) or not source.is_file():
        return
    folder = prompt_ledger.directory()
    with prompt_ledger.writing(folder) as write:
        state = _state(folder)
        if state is None:
            return
        start = datetime.fromisoformat(state["start"])
        session = source.stem
        offset = state["offsets"].get(session, -1)
        queues = state.setdefault("queues", {})
        with source.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            since = start if not 0 <= offset <= size else None
            if since is not None:
                offset = 0
                _ = queues.pop(session, None)
            checkpoint = queues.get(session)
            queue_start = 0 if checkpoint is None else checkpoint.get("oldest_attachment", offset)
            _ = stream.seek(offset)
            if queue_start == offset or any(marker in line for line in _complete_lines(stream, size)
                                            for marker in QUEUE_MARKERS):
                # Recover older state on the first queue change.
                _ = stream.seek(queue_start)
                scan = QueuedDeliveryScan(() if checkpoint is None else checkpoint["removes_without_attachment"])
                for position, row in _rows(stream, size, QUEUE_MARKERS):
                    for words in scan.delivered(row, position):
                        if position >= offset and (since is None or words.time >= since):
                            source_kind = _delivered_source(folder, session, words, scan.absorbed[words.source_uuid])
                            write(prompt_ledger.Entry(session, words.full_text, words.time, source_kind))
                queues[session] = scan.checkpoint()
            state["offsets"][session] = stream.tell()
        _save(folder, state)


def record_session_queued(session_id: str, transcript: str) -> None:
    """Record the queued prompts of one session, only from that session's own transcript."""
    source = Path(transcript).resolve()
    if source.stem == session_id and transcripts.in_account_projects(source):
        record_queued(source)


def _session_files(home: Path) -> list[Path]:
    """The top-level conversation files of every account, once each."""
    return sorted({path.resolve() for path in home.glob(".claude*/projects/*/*.jsonl")})


def _recent_words(path: Path, since: datetime) -> tuple[list[TranscriptPrompt], int, QueueCheckpoint]:
    """Read recent prompts and record the bounds for the next queue scan."""
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        _ = stream.seek(0)
        scan = QueuedDeliveryScan(())
        found: list[TranscriptPrompt] = []
        for position, row in _rows(stream, size, (TYPED_MARKER, *QUEUE_MARKERS)):
            found.extend(words for words in typed_turn(row)
                         if words.time >= since and not isinstance(words, TypedCommandWords))
            found.extend(words for words in scan.delivered(row, position) if words.time >= since)
        return found, stream.tell(), scan.checkpoint()


def import_recent(now: datetime, days: int = IMPORT_DAYS) -> int:
    """Add the prompts nate typed in the last days, once; return how many lines it added.

    The files are read without the record lock, so typed prompts are not held while the import reads.
    """
    folder = prompt_ledger.directory()
    if _state(folder) is not None:
        return 0
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / IMPORT_LOCK_NAME).open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another prompt started the import first; one read of the files is enough.
            return 0
        return _import(folder, now, days)


def _import(folder: Path, now: datetime, days: int) -> int:
    since = now - timedelta(days=days)
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    entries: list[prompt_ledger.Entry] = []
    offsets: dict[str, int] = {}
    queues: dict[str, QueueCheckpoint] = {}
    for path in _session_files(home):
        if not transcripts.in_account_projects(path):
            continue
        status = path.stat()
        if datetime.fromtimestamp(status.st_mtime, UTC) < since:
            # A file unchanged since before the window ends with a whole line.
            offsets[path.stem] = status.st_size
            continue
        found, offsets[path.stem], queues[path.stem] = _recent_words(path, since)
        entries.extend(prompt_ledger.Entry(path.stem, words.full_text, words.time, "imported", now) for words in found)
    with prompt_ledger.writing(folder) as write:
        if _state(folder) is not None:
            return 0
        for entry in sorted(entries, key=lambda item: item.moment):
            write(entry)
        _save(folder, QueuedState(start=now.isoformat(), offsets=offsets, queues=queues))
    return len(entries)


def wait_for_import(folder: Path) -> None:
    """Wait for a running import to end when the record has no start, so a check reads its lines."""
    if _state(folder) is not None:
        return
    try:
        handle = (folder / IMPORT_LOCK_NAME).open("rb")
    except OSError:
        # No import has started, so there is nothing to wait for.
        return
    with handle:
        fcntl.flock(handle, fcntl.LOCK_SH)


def start_import_if_new() -> None:
    """Start the one import in its own process when the record has none, so the prompt does not wait."""
    if _state(prompt_ledger.directory()) is None:
        _ = subprocess.Popen([sys.executable, __file__, "import"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    _ = actions.add_parser("import", help="add the prompts of the last days once")
    queued = actions.add_parser("queued", help="add the queued prompts of one session transcript")
    _ = queued.add_argument("session_id")
    _ = queued.add_argument("transcript")
    arguments = parser.parse_args(argv)
    if cast(str, arguments.action) == "queued":
        record_session_queued(cast(str, arguments.session_id), cast(str, arguments.transcript))
        return 0
    print(f"Imported {import_recent(datetime.now(UTC))} prompts.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
