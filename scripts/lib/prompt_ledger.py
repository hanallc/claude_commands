"""Keep a chained record of the prompts nate types (List 923).

Each line holds the session id, the prompt sha256, the time, the source and the
sha256 of the line before it. The UserPromptSubmit hook writes typed and script lines.
prompt_record writes imported lines, and one line for each prompt from the queue of a
busy session: queued, script or unproved. A change to an old line breaks the chain.
The record holds no prompt text. One file holds each month, and no part deletes a month
file. behavior_request accepts a quote only when the record has a line of nate for it.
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
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal, TypedDict, cast

from scripts.alerts import switch
from scripts.lib import conf
from scripts.message import session_send

GENESIS = "0" * 64
MONTH = re.compile(r"\d{4}-\d{2}")
SUFFIX = ".jsonl"
LOCK_NAME = ".lock"
CHECKED_NAME = ".checked.json"
TAIL_BYTES = 4096
KEYS = frozenset({"session_id", "prompt_sha256", "time", "previous", "source"})
# Typed lines come from the prompt hook, queued lines from the conversation file, imported lines from the
# one import at deploy, and console lines from a Go button press (List 232). A script line marks words that a
# script typed. An unproved line marks a queued prompt that has no line of the prompt hook.
type Source = Literal["typed", "queued", "script", "unproved", "imported", "console"]
type HookSource = Literal["typed", "script"]
SOURCES: frozenset[Source] = frozenset({"typed", "queued", "script", "unproved", "imported", "console"})
QUOTE_SOURCES: frozenset[Source] = frozenset({"typed", "queued", "imported"})
EXTRA_KEYS = {"imported": frozenset({"imported_at"}), "console": frozenset({"item", "action", "signature"})}


class Line(TypedDict):
    session_id: str
    prompt_sha256: str
    time: str
    previous: str
    source: Source


@dataclass(frozen=True)
class Entry:
    """One prompt to record: the time is when the words were given, not when the line is written."""
    session_id: str
    prompt: str
    moment: datetime
    source: Source = "typed"
    imported_at: datetime | None = None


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
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    source = fields.get("source")
    if (not isinstance(source, str) or source not in SOURCES
            or frozenset(fields) != KEYS | EXTRA_KEYS.get(source, frozenset())
            or not all(isinstance(item, str) for item in fields.values())):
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


def _now() -> datetime:
    return datetime.now(UTC)


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds")


@contextmanager
def writing(folder: Path | None = None) -> Generator[Callable[[Entry], None]]:
    """Hold the record lock and yield a function that appends one entry to the chain."""
    folder = folder or directory()
    with _locked(folder):
        files = month_files(folder)
        last = [next((text for path in reversed(files) if (text := _last_line(path))), "")]
        # The file follows the time of the write, so the file order stays the chain order.
        target = max([folder / f"{_now():%Y-%m}{SUFFIX}", *files])

        def write(entry: Entry) -> None:
            fields = {"session_id": entry.session_id, "prompt_sha256": digest(entry.prompt),
                      "time": _stamp(entry.moment), "source": entry.source,
                      "previous": digest(last[0]) if last[0] else GENESIS}
            if entry.imported_at is not None:
                fields["imported_at"] = _stamp(entry.imported_at)
            line = json.dumps(fields, sort_keys=True)
            handle = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                _ = os.write(handle, f"{line}\n".encode())
                os.fsync(handle)
            finally:
                os.close(handle)
            last[0] = line

        yield write


def append(session_id: str, prompt: str, moment: datetime, folder: Path | None = None,
           source: Source = "typed") -> None:
    """Append the line for one submitted prompt under the record lock."""
    with writing(folder) as write:
        write(Entry(session_id, prompt, moment, source))


def _moment(line: Line) -> datetime | None:
    try:
        moment = datetime.fromisoformat(line["time"])
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def hook_source(folder: Path, session_id: str, prompt: str, since: datetime,
                until: datetime) -> HookSource | None:
    """Return the source that the prompt hook gave the first submission of this prompt in the period."""
    wanted = digest(prompt)
    found: list[tuple[datetime, HookSource]] = []
    for path in month_files(folder):
        # A line is written at or after its time, so only month files from that month on can hold it.
        if path.stem < f"{since.astimezone(UTC):%Y-%m}":
            continue
        for raw in path.read_text(errors="replace").splitlines():
            if (wanted in raw and (line := parse(raw)) is not None and line["session_id"] == session_id
                    and line["source"] in ("typed", "script")
                    and (moment := _moment(line)) is not None and since <= moment <= until):
                found.append((moment, line["source"]))
    return min(found)[1] if found else None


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

    def _load(self, path: Path) -> None:
        if path.name in self.read:
            return
        self.read.add(path.name)
        try:
            text = path.read_text(errors="replace")
        except OSError:
            return
        for raw in text.splitlines():
            if (line := parse(raw)) is None or line["source"] not in QUOTE_SOURCES:
                continue
            if (moment := _moment(line)) is not None:
                self.times[(line["session_id"], line["prompt_sha256"])].append(moment)

    def has(self, session_id: str, prompt: str, moment: datetime) -> bool:
        """Whether a line records this prompt in this session within the match seconds of `moment`."""
        window = timedelta(seconds=self.seconds)
        # A line is written at or after its time, so only month files from that month on can hold it.
        first = f"{(moment - window).astimezone(UTC):%Y-%m}"
        for path in month_files(self.folder):
            if path.stem >= first:
                self._load(path)
        return any(abs(recorded - moment) <= window for recorded in self.times[(session_id, digest(prompt))])


# The Prompt ledger row on the Alerts page (scripts/alerts/registry.py).
LEDGER_ALERT = 44


def alert(breaks: Sequence[Break]) -> None:
    if not switch.allowed(LEDGER_ALERT):
        return
    from scripts.production import duty_alert

    first = breaks[0]
    where = f"{first.file} line {first.line}" if first.file else f"line {first.line}"
    text = (f"prompt record: the daily chain check found {len(breaks)} breaks. First: {where}, {first.reason}. "
            "A break means a record line changed or went away. Read: scripts/lib/prompt_ledger.py check.")
    recipient = duty_alert.configured(conf.read("prompt_ledger"), "alert_to")
    command = session_send.send_argv("--to", recipient.address, "--from", "prompt-ledger",
                                     "--text", recipient.message(text), urgent=False)
    _ = subprocess.run(command, stdin=subprocess.DEVNULL, check=False, timeout=60)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("action", choices=("check", "daily"))
    action = cast(str, parser.parse_args(argv).action)
    folder = directory()
    breaks = check(folder, datetime.now(UTC).date())
    for item in breaks:
        print(f"{item.file or '-'}:{item.line}: {item.reason}")
    if action == "daily" and breaks:
        try:
            alert(breaks)
        except (OSError, conf.Unusable, subprocess.SubprocessError) as error:
            print(f"prompt-ledger: {error}", file=sys.stderr)
    if action == "check" and not breaks:
        print("The chain is whole.")
    return 1 if breaks else 0


if __name__ == "__main__":
    raise SystemExit(main())
