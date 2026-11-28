"""Search Nate's typed turns in Claude transcripts."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from itertools import repeat
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys
from typing import cast

from scripts.lib import transcripts
from scripts.production.behavior_request import NateWords, typed_turn


# Native Claude JSON uses literal ASCII for these fields. Skip tool output before decoding JSON.
HUMAN_ORIGIN = re.compile(rb'"turnOrigin"[ \t\r]*:[ \t\r]*"human"')
INTERRUPTIONS = frozenset({"[Request interrupted by user]", "[Request interrupted by user for tool use]"})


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


def transcript_matches(path: Path, pattern: re.Pattern[str]) -> list[NateTurn]:
    source = transcripts.transcript_source(path)
    matches: list[NateTurn] = []
    with closing(transcripts.transcript_lines(source)) as lines:
        for number, line in enumerate(lines, 1):
            if not HUMAN_ORIGIN.search(line):
                continue
            try:
                row = cast(object, json.loads(line))
            except (ValueError, UnicodeError):
                continue
            for words in typed_turn(row):
                if words.text.strip() not in INTERRUPTIONS and pattern.search(words.text):
                    matches.append(NateTurn(source, number, words))
    return matches


def find_turns(pattern: re.Pattern[str]) -> list[NateTurn]:
    paths = transcripts.distinct_files(
        path for folder in transcripts.config_dirs()
        for path in transcripts.transcript_paths(folder / "projects", "*/*.jsonl")
    )
    # Start the longest reads first so the workers finish close together.
    paths.sort(key=lambda path: transcripts.transcript_source(path).stat().st_size, reverse=True)
    if not paths:
        return []
    workers = min(len(paths), os.cpu_count() or 1, 12)
    with ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("fork")) as executor:
        matches = [turn for group in executor.map(transcript_matches, paths, repeat(pattern)) for turn in group]
    return sorted(matches, key=lambda turn: (turn.path, turn.line))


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
