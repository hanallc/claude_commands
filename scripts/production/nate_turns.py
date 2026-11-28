"""Search Nate's typed turns in Claude transcripts."""
from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime
import json
import multiprocessing
from multiprocessing.connection import Connection
from multiprocessing.process import BaseProcess
import os
from pathlib import Path
import re
import stat
import sys
from typing import TYPE_CHECKING, cast

from scripts.lib import file_lock, transcripts
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.showrunner_state import state_root
from scripts.production.behavior_request import NateWords, typed_turn

if TYPE_CHECKING:
    from multiprocessing.connection import PipeConnection


INTERRUPTIONS = frozenset({"[Request interrupted by user]", "[Request interrupted by user for tool use]"})
INDEX_VERSION = 3


@dataclass(frozen=True)
class NateTurn:
    path: Path
    line: int
    words: NateWords

    def json_line(self) -> str:
        return json.dumps({
            "path": str(self.path),
            "line": self.line,
            "timestamp": self.words.time.isoformat(),
            "text": self.words.text,
        })


@dataclass(frozen=True)
class TranscriptStamp:
    size: int
    mtime_ns: int
    device: int
    inode: int

    @classmethod
    def from_stat(cls, status: os.stat_result) -> TranscriptStamp:
        return cls(status.st_size, status.st_mtime_ns, status.st_dev, status.st_ino)

    def grew_from(self, previous: TranscriptStamp) -> bool:
        return self.device == previous.device and self.inode == previous.inode and self.size > previous.size


@dataclass(frozen=True)
class LiveTranscript:
    logical: Path
    path: Path
    stamp: TranscriptStamp


@dataclass(frozen=True)
class TranscriptTurns:
    stamp: TranscriptStamp
    turns: list[NateTurn]


@dataclass(frozen=True)
class TranscriptPosition:
    offset: int
    lines: int


START = TranscriptPosition(0, 0)


@dataclass(frozen=True)
class PlainTranscriptTurns(TranscriptTurns):
    position: TranscriptPosition


def read_transcript_turns(path: Path, lines: Iterable[bytes], start: TranscriptPosition = START,
                          *, size_limit: int | None = None) -> tuple[TranscriptPosition, list[NateTurn]]:
    offset, number = start.offset, start.lines
    turns: list[NateTurn] = []
    for line in lines:
        if not line.endswith(b"\n"):
            continue
        end = offset + len(line)
        if size_limit is not None and end > size_limit:
            break
        offset = end
        number += 1
        # JSON can escape the key or encode the row as UTF-16 or UTF-32.
        if b'"turnOrigin"' not in line and b"\\u" not in line and b"\x00" not in line[:4]:
            continue
        try:
            row = cast(object, json.loads(line))
        except (ValueError, UnicodeError):
            continue
        for words in typed_turn(row):
            if words.text.strip() not in INTERRUPTIONS:
                turns.append(NateTurn(path, number, words))
    return TranscriptPosition(offset, number), turns


def index_turn(path: Path, row: object) -> NateTurn:
    match row:
        case [int(line), str(timestamp), str(text)] if line > 0:
            time = datetime.fromisoformat(timestamp)
            if time.utcoffset() is not None:
                return NateTurn(path, line, NateWords(text, time))
        case _:
            pass
    raise ValueError("Invalid indexed turn")


def read_index(index: Path) -> dict[Path, TranscriptTurns] | None:
    try:
        data = cast(object, json.loads(index.read_bytes()))
        if not isinstance(data, dict):
            return None
        fields = cast(dict[str, object], data)
        entries = fields.get("transcripts")
        if fields.get("version") != INDEX_VERSION or not isinstance(entries, dict):
            return None
        result: dict[Path, TranscriptTurns] = {}
        for name, entry in cast(dict[str, object], entries).items():
            path = Path(name)
            if not path.is_absolute() or not isinstance(entry, list):
                return None
            match cast(list[object], entry):
                case [int(size), int(mtime_ns), int(device), int(inode), rows, *position] if size >= 0 and isinstance(rows, list):
                    turns = [index_turn(path, row) for row in cast(list[object], rows)]
                    stamp = TranscriptStamp(size, mtime_ns, device, inode)
                case _:
                    return None
            match position:
                case [] if path.suffix == ".zst":
                    result[path] = TranscriptTurns(stamp, turns)
                case [int(offset), int(lines)] if path.suffix == ".jsonl" and 0 <= lines <= offset <= size:
                    if any(turn.line > lines for turn in turns):
                        return None
                    result[path] = PlainTranscriptTurns(stamp, turns, TranscriptPosition(offset, lines))
                case _:
                    return None
        return result
    except (FileNotFoundError, ValueError, RecursionError):
        return None


def write_index(index: Path, entries: dict[Path, TranscriptTurns]) -> None:
    records: dict[str, list[object]] = {}
    for path, entry in entries.items():
        stamp = entry.stamp
        rows = [[turn.line, turn.words.time.isoformat(), turn.words.text] for turn in entry.turns]
        record: list[object] = [stamp.size, stamp.mtime_ns, stamp.device, stamp.inode, rows]
        if isinstance(entry, PlainTranscriptTurns):
            record.extend((entry.position.offset, entry.position.lines))
        records[str(path)] = record
    data = {"version": INDEX_VERSION, "transcripts": records}
    write_bytes_atomic(index, json.dumps(data, separators=(",", ":")).encode("utf-8"), mode=0o600)


def live_sources(logical_paths: Iterable[Path], roots: set[Path]) -> dict[Path, LiveTranscript]:
    sources: dict[Path, LiveTranscript] = {}
    for logical in logical_paths:
        for candidate in (logical, logical.with_suffix(".jsonl.zst")):
            path = candidate.resolve()
            if (transcripts.uncompressed_path(path).suffix != ".jsonl"
                    or not transcripts.is_claude_transcript(path, roots)):
                continue
            try:
                status = path.stat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(status.st_mode):
                stamp = TranscriptStamp.from_stat(status)
                _ = sources.setdefault(path, LiveTranscript(logical, path, stamp))
                break
    return sources


def scan(source: LiveTranscript, previous: TranscriptTurns | None) -> TranscriptTurns | None:
    try:
        if source.path.suffix == ".zst":
            with closing(transcripts.transcript_source_lines(source.path)) as lines:
                _, turns = read_transcript_turns(source.path, lines)
            return TranscriptTurns(source.stamp, turns)
        with source.path.open("rb") as stream:
            stamp = TranscriptStamp.from_stat(os.fstat(stream.fileno()))
            if isinstance(previous, PlainTranscriptTurns) and stamp.grew_from(previous.stamp):
                _ = stream.seek(previous.position.offset)
                position, turns = read_transcript_turns(source.path, stream, previous.position, size_limit=stamp.size)
                return PlainTranscriptTurns(stamp, previous.turns + turns, position)
            position, turns = read_transcript_turns(source.path, stream, size_limit=stamp.size)
            return PlainTranscriptTurns(stamp, turns, position)
    except FileNotFoundError:
        return None


def scan_batch(sources: list[LiveTranscript], previous: dict[Path, TranscriptTurns], receive: Connection | PipeConnection,
               send: Connection | PipeConnection) -> None:
    receive.close()
    with send:
        try:
            entries = [(source.path, entry) for source in sources
                       if (entry := scan(source, previous.get(source.path))) is not None]
        except OSError as error:
            send.send(error)
        else:
            send.send(entries)


def finish_scan(process: BaseProcess) -> None:
    if process.is_alive():
        process.terminate()
    process.join()
    process.close()


def parallel_scan(pending: list[LiveTranscript], previous: dict[Path, TranscriptTurns],
                  workers: int) -> Iterator[tuple[Path, TranscriptTurns]]:
    """Use pipes so the workers need no writable semaphore files."""
    pending.sort(key=lambda source: source.stamp.size, reverse=True)
    context = multiprocessing.get_context("fork")
    with ExitStack() as cleanup:
        readers: list[tuple[Connection | PipeConnection, BaseProcess]] = []
        for offset in range(workers):
            receive, send = context.Pipe(duplex=False)
            _ = cleanup.enter_context(receive)
            with send:
                process = context.Process(target=scan_batch, args=(pending[offset::workers], previous, receive, send))
                process.start()
            _ = cleanup.callback(finish_scan, process)
            readers.append((receive, process))
        for receive, process in readers:
            try:
                entries = cast(list[tuple[Path, TranscriptTurns]] | OSError, receive.recv())
            except EOFError as error:
                raise OSError("A transcript scan ended without a result") from error
            process.join()
            if isinstance(entries, OSError):
                raise entries
            yield from entries


def read_entries(sources: Iterable[LiveTranscript], previous: dict[Path, TranscriptTurns]) -> dict[Path, TranscriptTurns]:
    current: dict[Path, TranscriptTurns] = {}
    pending: list[LiveTranscript] = []
    for source in sources:
        if (entry := previous.get(source.path)) is not None and entry.stamp == source.stamp:
            current[source.path] = entry
        else:
            pending.append(source)
    workers = min(len(pending), os.cpu_count() or 1, 12)
    if workers > 1:
        current.update(parallel_scan(pending, previous, workers))
    else:
        for source in pending:
            if (entry := scan(source, previous.get(source.path))) is not None:
                current[source.path] = entry
    return current


def available(path: Path) -> bool:
    return path.is_file() and path.resolve() == path


def current_entries(previous: dict[Path, TranscriptTurns]) -> dict[Path, TranscriptTurns]:
    roots = transcripts.claude_project_roots()
    paths = (transcripts.uncompressed_path(path) for root in sorted(roots)
             for path in transcripts.transcript_paths(root, "*/*.jsonl"))
    sources = live_sources(paths, roots)
    current = read_entries(sources.values(), previous)
    retry: list[Path] = []
    for path, source in sources.items():
        if path not in current or not available(path):
            _ = current.pop(path, None)
            retry.append(source.logical)
    # Retry the logical path once if retention removed the selected file.
    recovered = read_entries(live_sources(retry, roots).values(), previous)
    current.update((path, entry) for path, entry in recovered.items() if available(path))
    return current


def refresh_index() -> None:
    """Publish the index before the behavior check starts the reviewer."""
    index = state_root() / "nate-turns.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(index.with_suffix(".lock")):
        cached = read_index(index)
        entries = current_entries(cached or {})
        if entries != cached:
            write_index(index, entries)


def find_turns(pattern: re.Pattern[str]) -> list[NateTurn]:
    index = state_root() / "nate-turns.json"
    entries = current_entries(read_index(index) or {})
    return [turn for path in sorted(entries) for turn in entries[path].turns if pattern.search(turn.words.text)]


def main(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("pattern", help="Case-insensitive regular expression.")
    args = parser.parse_args(arguments)
    try:
        matches = find_turns(re.compile(cast(str, args.pattern), re.IGNORECASE))
    except (OSError, re.error) as error:
        print(f"nate_turns: {error}", file=sys.stderr)
        return 1
    for turn in matches:
        print(turn.json_line())
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
