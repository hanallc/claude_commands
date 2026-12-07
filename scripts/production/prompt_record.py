"""Add queued and imported prompts to the prompt record (List 923).

Claude Code runs no prompt hook for words that nate types while a session works. They
reach the conversation file only, which the List 922 guard keeps from agent writes.
`record_queued` reads each conversation file from the offset of its last read and adds
a queued line for each new prompt. `import_recent` runs once, at the first typed prompt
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
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import BinaryIO, TypedDict, cast

from scripts.lib import atomic_file, prompt_ledger, transcripts
from scripts.production.nate_turns import NateWords, queued_turn, typed_turn

STATE_NAME = ".queued.json"
IMPORT_LOCK_NAME = ".import.lock"
IMPORT_DAYS = 7


class QueuedState(TypedDict):
    start: str
    offsets: dict[str, int]


def _state(folder: Path) -> QueuedState | None:
    try:
        state = cast(QueuedState, json.loads((folder / STATE_NAME).read_text()))
        _ = datetime.fromisoformat(state["start"]), dict(state["offsets"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return state


def _save(folder: Path, state: QueuedState) -> None:
    atomic_file.write_text_atomic(folder / STATE_NAME, json.dumps(state, sort_keys=True))


# Only rows with one of these keys can hold a prompt; most rows are tool output and are not parsed.
TYPED_MARKER = b'"promptSource"'
QUEUED_MARKER = b'"queued_command"'


def _rows(lines: Iterable[bytes], markers: tuple[bytes, ...]) -> Iterator[object]:
    for raw in lines:
        if not any(marker in raw for marker in markers):
            continue
        try:
            yield cast(object, json.loads(raw))
        except (ValueError, UnicodeError):
            continue


def _complete_lines(stream: BinaryIO, end: int) -> Iterator[bytes]:
    """Yield the whole lines from the stream position up to `end`; a last line without its newline stays out."""
    while stream.tell() < end:
        line = stream.readline(end - stream.tell())
        if not line.endswith(b"\n"):
            _ = stream.seek(stream.tell() - len(line))
            return
        yield line


def record_queued(path: Path) -> None:
    """Add a queued line for each prompt nate typed while the session worked, from the offset of the last read.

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
        offset = state["offsets"].get(source.stem)
        with source.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            # A file new to the record is read from its start, and its rows before the start stay out.
            # A known file is read from its offset: each row after it is new, whatever its time.
            since = start if offset is None or offset > size else None
            _ = stream.seek(0 if since else cast(int, offset))
            for row in _rows(_complete_lines(stream, size), (QUEUED_MARKER,)):
                for words in queued_turn(row):
                    if since is None or words.time >= since:
                        write(prompt_ledger.Entry(source.stem, words.text, words.time, "queued"))
            state["offsets"][source.stem] = stream.tell()
        _save(folder, state)


def record_session_queued(session_id: str, transcript: str) -> None:
    """Record the queued prompts of one session, only from that session's own transcript."""
    source = Path(transcript).resolve()
    if source.stem == session_id and transcripts.in_account_projects(source):
        record_queued(source)


def _session_files(home: Path) -> list[Path]:
    """The top-level conversation files of every account, once each."""
    return sorted({path.resolve() for path in home.glob(".claude*/projects/*/*.jsonl")})


def _recent_words(path: Path, since: datetime) -> tuple[list[NateWords], int]:
    """Read the typed and queued prompts since `since` from one file, and the offset of its last whole line."""
    found: list[NateWords] = []
    turns: tuple[Callable[[object], Iterator[NateWords]], ...] = (typed_turn, queued_turn)
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        _ = stream.seek(0)
        for row in _rows(_complete_lines(stream, size), (TYPED_MARKER, QUEUED_MARKER)):
            found.extend(words for turn in turns for words in turn(row) if words.time >= since)
        return found, stream.tell()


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
    for path in _session_files(home):
        if not transcripts.in_account_projects(path):
            continue
        status = path.stat()
        if datetime.fromtimestamp(status.st_mtime, UTC) < since:
            # A file unchanged since before the window ends with a whole line.
            offsets[path.stem] = status.st_size
            continue
        found, offsets[path.stem] = _recent_words(path, since)
        entries.extend(prompt_ledger.Entry(path.stem, words.text, words.time, "imported", now) for words in found)
    with prompt_ledger.writing(folder) as write:
        if _state(folder) is not None:
            return 0
        for entry in sorted(entries, key=lambda item: item.moment):
            write(entry)
        _save(folder, QueuedState(start=now.isoformat(), offsets=offsets))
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
