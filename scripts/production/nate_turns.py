"""Search Nate's typed turns in Claude transcripts."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys
from typing import cast

from scripts.lib import file_lock, transcripts
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.lib.showrunner_state import state_root
from scripts.production.behavior_request import NateWords, typed_turn


# Native Claude JSON uses literal ASCII for these fields. Skip tool output before decoding JSON.
HUMAN_ORIGIN = re.compile(rb'"turnOrigin"[ \t\r]*:[ \t\r]*"human"')
INTERRUPTIONS = frozenset({"[Request interrupted by user]", "[Request interrupted by user for tool use]"})
INDEX_VERSION = 1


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

    @classmethod
    def read(cls, path: Path) -> TranscriptStamp:
        status = path.stat()
        return cls(status.st_size, status.st_mtime_ns)


@dataclass(frozen=True)
class TranscriptTurns:
    stamp: TranscriptStamp
    turns: list[NateTurn]


def read_transcript_turns(path: Path) -> list[NateTurn]:
    turns: list[NateTurn] = []
    with closing(transcripts.transcript_lines(path)) as lines:
        for number, line in enumerate(lines, 1):
            if not HUMAN_ORIGIN.search(line):
                continue
            try:
                row = cast(object, json.loads(line))
            except (ValueError, UnicodeError):
                continue
            for words in typed_turn(row):
                if words.text.strip() not in INTERRUPTIONS:
                    turns.append(NateTurn(path, number, words))
    return turns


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
                case [int(size), int(mtime_ns), rows] if size >= 0 and isinstance(rows, list):
                    result[path] = TranscriptTurns(
                        TranscriptStamp(size, mtime_ns),
                        [index_turn(path, row) for row in cast(list[object], rows)],
                    )
                case _:
                    return None
        return result
    except (FileNotFoundError, ValueError, RecursionError):
        return None


def write_index(index: Path, entries: dict[Path, TranscriptTurns]) -> None:
    data = {
        "version": INDEX_VERSION,
        "transcripts": {
            str(path): [entry.stamp.size, entry.stamp.mtime_ns,
                        [[turn.line, turn.words.time.isoformat(), turn.words.text] for turn in entry.turns]]
            for path, entry in entries.items()
        },
    }
    write_bytes_atomic(index, json.dumps(data, separators=(",", ":")).encode("utf-8"), mode=0o600)


def refresh_index(index: Path) -> dict[Path, TranscriptTurns]:
    cached = read_index(index)
    previous = cached if cached is not None else {}
    paths = transcripts.distinct_files(
        path for folder in transcripts.config_dirs()
        for path in transcripts.transcript_paths(folder / "projects", "*/*.jsonl")
    )
    current: dict[Path, TranscriptTurns] = {}
    changed: dict[Path, TranscriptStamp] = {}
    for path in paths:
        try:
            stamp = TranscriptStamp.read(path)
        except FileNotFoundError:
            continue
        if (entry := previous.get(path)) is not None and entry.stamp == stamp:
            current[path] = entry
        else:
            changed[path] = stamp
    # Read the largest changed transcripts first. Keep the stamp from before the read.
    pending = sorted(changed, key=lambda path: changed[path].size, reverse=True)
    workers = min(len(pending), os.cpu_count() or 1, 12)
    if workers > 1:
        with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("fork")) as executor:
            for path, turns in zip(pending, executor.map(read_transcript_turns, pending), strict=True):
                current[path] = TranscriptTurns(changed[path], turns)
    else:
        for path in pending:
            current[path] = TranscriptTurns(changed[path], read_transcript_turns(path))
    if cached is None or pending or current.keys() != previous.keys():
        write_index(index, current)
    return current


def find_turns(pattern: re.Pattern[str]) -> list[NateTurn]:
    index = state_root() / "nate-turns.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(index.with_suffix(".lock")):
        entries = refresh_index(index)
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
