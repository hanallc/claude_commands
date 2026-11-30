"""Keep a chained record of the prompts nate types (List 923).

The UserPromptSubmit hook appends one line for each typed prompt: the session id,
the prompt sha256, the time and the sha256 of the line before it. A change to an
old line breaks the chain. The record holds no prompt text. One file holds each
month, and no part deletes a month file. behavior_request accepts a typed quote
only when the record has a line for it.
"""
from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import conf

GENESIS = "0" * 64
MONTH = re.compile(r"\d{4}-\d{2}")
SUFFIX = ".jsonl"
LOCK_NAME = ".lock"
CHECKED_NAME = ".checked.json"
TAIL_BYTES = 4096
KEYS = frozenset({"session_id", "prompt_sha256", "time", "previous"})


class Line(TypedDict):
    session_id: str
    prompt_sha256: str
    time: str
    previous: str


class Checked(TypedDict):
    date: str
    lines: int
    last: str


@dataclass(frozen=True)
class Break:
    file: str
    line: int
    reason: str


def directory() -> Path:
    return Path(conf.read("prompt_ledger").text("directory")).expanduser()


def match_seconds() -> int:
    return conf.read("prompt_ledger").whole("match_seconds")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def month_files(folder: Path) -> list[Path]:
    return sorted(path for path in folder.glob(f"*{SUFFIX}") if MONTH.fullmatch(path.stem))


def parse(text: str) -> Line | None:
    try:
        value = cast(object, json.loads(text))
    except ValueError:
        return None
    if not isinstance(value, dict) or frozenset(cast(dict[str, object], value)) != KEYS:
        return None
    fields = cast(dict[str, object], value)
    if not all(isinstance(item, str) for item in fields.values()):
        return None
    return cast(Line, cast(object, fields))


def _last_line(path: Path) -> str:
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        _ = stream.seek(max(0, size - TAIL_BYTES))
        lines = stream.read().decode(errors="replace").splitlines()
    return lines[-1] if lines else ""


@contextmanager
def _locked(folder: Path) -> Generator[None]:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / LOCK_NAME).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def append(session_id: str, prompt: str, moment: datetime, folder: Path | None = None) -> None:
    """Append the line for one typed prompt under the record lock."""
    folder = folder or directory()
    with _locked(folder):
        files = month_files(folder)
        previous = next((text for path in reversed(files) if (text := _last_line(path))), "")
        line = json.dumps({"session_id": session_id, "prompt_sha256": digest(prompt),
                           "time": moment.astimezone(UTC).isoformat(timespec="milliseconds"),
                           "previous": digest(previous) if previous else GENESIS}, sort_keys=True)
        # A clock that goes back keeps the line in the newest file, so the file order stays the chain order.
        target = max([folder / f"{moment.astimezone(UTC):%Y-%m}{SUFFIX}", *files])
        handle = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            _ = os.write(handle, f"{line}\n".encode())
            os.fsync(handle)
        finally:
            os.close(handle)


def chain(folder: Path) -> tuple[list[Break], list[str]]:
    """Walk every month file and return the breaks and the hash of each line in order."""
    breaks: list[Break] = []
    hashes: list[str] = []
    for path in month_files(folder):
        for number, text in enumerate(path.read_text(errors="replace").splitlines(), 1):
            line = parse(text)
            if line is None:
                breaks.append(Break(path.name, number, "unreadable line"))
            elif line["previous"] != (hashes[-1] if hashes else GENESIS):
                breaks.append(Break(path.name, number, "the hash of the line before does not agree"))
            hashes.append(digest(text))
    return breaks, hashes


def check(folder: Path, today: date) -> list[Break]:
    """Check the chain and that the last line of the last check is still in it, then save this check."""
    with _locked(folder):
        breaks, hashes = chain(folder)
        checked_path = folder / CHECKED_NAME
        try:
            before = cast(Checked, json.loads(checked_path.read_text()))
            if before["lines"] and (len(hashes) < before["lines"] or hashes[before["lines"] - 1] != before["last"]):
                breaks.append(Break("", before["lines"], "a line of the last check went away or changed"))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        last = hashes[-1] if hashes else GENESIS
        _ = checked_path.write_text(json.dumps(Checked(date=today.isoformat(), lines=len(hashes), last=last)))
    return breaks


def daily_due(folder: Path, today: date) -> bool:
    try:
        return cast(Checked, json.loads((folder / CHECKED_NAME).read_text()))["date"] != today.isoformat()
    except (OSError, ValueError, KeyError, TypeError):
        return True


def start_daily_check() -> None:
    """Start the daily check in its own process when today has none, so the prompt does not wait."""
    if daily_due(directory(), datetime.now(UTC).date()):
        _ = subprocess.Popen([sys.executable, __file__, "daily"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)


@dataclass
class Index:
    """The record lines by session and prompt hash, read one month file at a time."""
    folder: Path
    seconds: int
    times: defaultdict[tuple[str, str], list[datetime]] = field(default_factory=lambda: defaultdict(list))
    read: set[str] = field(default_factory=set)

    @classmethod
    def current(cls) -> Index:
        return cls(directory(), match_seconds())

    def _load(self, month: str) -> None:
        if month in self.read:
            return
        self.read.add(month)
        try:
            text = (self.folder / f"{month}{SUFFIX}").read_text(errors="replace")
        except OSError:
            return
        for raw in text.splitlines():
            if (line := parse(raw)) is None:
                continue
            try:
                moment = datetime.fromisoformat(line["time"])
            except ValueError:
                continue
            if moment.utcoffset() is not None:
                self.times[(line["session_id"], line["prompt_sha256"])].append(moment)

    def has(self, session_id: str, prompt: str, moment: datetime) -> bool:
        """Whether a line records this prompt in this session within the match seconds of `moment`."""
        window = timedelta(seconds=self.seconds)
        for edge in (moment - window, moment + window):
            self._load(f"{edge.astimezone(UTC):%Y-%m}")
        return any(abs(recorded - moment) <= window for recorded in self.times[(session_id, digest(prompt))])


def alert(breaks: Sequence[Break]) -> None:
    first = breaks[0]
    where = f"{first.file} line {first.line}" if first.file else f"line {first.line}"
    text = (f"prompt record: the daily chain check found {len(breaks)} breaks. First: {where}, {first.reason}. "
            "A break means a record line changed or went away. Read: scripts/lib/prompt_ledger.py check.")
    send = Path(__file__).resolve().parent.parent / "message" / "send.py"
    _ = subprocess.run([sys.executable, str(send), "--to", conf.read("prompt_ledger").text("alert_to"),
                        "--from", "prompt-ledger", "--text", text], stdin=subprocess.DEVNULL, check=False, timeout=60)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("action", choices=("check", "daily"))
    action = cast(str, parser.parse_args(argv).action)
    folder = directory()
    breaks = check(folder, datetime.now(UTC).date())
    for item in breaks:
        print(f"{item.file or '-'}:{item.line}: {item.reason}")
    if action == "daily" and breaks:
        alert(breaks)
    if action == "check" and not breaks:
        print("The chain is whole.")
    return 1 if breaks else 0


if __name__ == "__main__":
    raise SystemExit(main())
