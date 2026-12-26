#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""One record line each time a limit stops or refuses work, and a reader for each workstation.

A caller at a limit calls `record` with the limit, its value and the work it stopped.
The line holds the time with its zone, the machine, the limit, the value, the work and a count.
It holds no email, token or file content. The recorder tries to print one line if a write fails.
A test run that reaches the live record gets LiveRecordInTest.

Usage: limit_stops.py --since 2026-12-01T09:00   the stops of each workstation since then
       limit_stops.py --since ... --here --json  the stops in this machine's record, as JSON lines
A `--since` time without a zone is in the user's zone.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import json
import os
import pwd
import shlex
import sys
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import conf, machines, ssh_command, testing_marker, user_zone

RECORD_NAME = "limit-stops/stops.jsonl"


@dataclass(frozen=True)
class ConfigLimit:
    """A limit set by a key in config/<file>.conf."""

    file: str
    key: str

    def name(self) -> str:
        return f"{self.file}.conf {self.key}"


@dataclass(frozen=True)
class CodeLimit:
    """A limit fixed in code, named by its file and constant or function."""

    place: str

    def name(self) -> str:
        return self.place


type Limit = ConfigLimit | CodeLimit


class StopLine(TypedDict):
    time: str
    zone: str
    machine: str
    limit: str
    value: float
    work: str
    count: int


class LiveRecordInTest(AssertionError):
    """A test run reaches the live record of this machine."""


def _account_home() -> Path:
    """The home folder of this account, which a test cannot change with HOME."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def record_path() -> Path:
    """This machine's record, under the XDG state folder; a test run gets a refusal for the live record."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    path = Path(state) / RECORD_NAME
    if (testing_marker.active_test_run_folder() is not None
            and path.resolve() == (_account_home() / ".local/state" / RECORD_NAME).resolve()):
        raise LiveRecordInTest(f"{path}: a test run reaches the live stop record. Give the test its own XDG_STATE_HOME.")
    return path


def _this_machine() -> str:
    """Return this workstation's alias, or the platform if the lookup fails.

    Suppress configuration warnings to keep the caller's output unchanged.
    """
    try:
        with conf.diagnostics(report=False):
            return machines.this_machine()
    except (OSError, ValueError, StopIteration):
        return sys.platform


@dataclass(frozen=True)
class StopSaved:
    """The recorder wrote the complete stop line."""


@dataclass(frozen=True)
class StopNotSaved:
    reason: str

    def report(self, limit: Limit, work: str) -> None:
        if sys.stderr is not None:
            with suppress(OSError, ValueError):
                print(f"limit stop not recorded: {limit.name()}: {work}: {self.reason}", file=sys.stderr)


def save_stop(limit: Limit, value: float, work: str, *, machine: str = "", count: int = 1) -> StopSaved | StopNotSaved:
    """Append one line for the stops and return the result without printing it."""
    try:
        moment = datetime.now().astimezone()
        line: StopLine = {"time": moment.isoformat(timespec="seconds"), "zone": moment.strftime("%Z"),
                          "machine": machine or _this_machine(), "limit": limit.name(), "value": value,
                          "work": work, "count": count}
        path = record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            data = (json.dumps(line) + "\n").encode()
            if os.write(descriptor, data) != len(data):
                raise OSError("incomplete stop record write")
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as error:
        return StopNotSaved(str(error))
    return StopSaved()


def record(limit: Limit, value: float, work: str, *, machine: str = "", count: int = 1) -> None:
    """Record the stops and report a failed write on stderr."""
    result = save_stop(limit, value, work, machine=machine, count=count)
    if isinstance(result, StopNotSaved):
        result.report(limit, work)


def record_spent(limit: Limit, value: float, allowed: float, elapsed: float, work: str) -> None:
    """Record a failed call that this limit stopped: it set the call's time and the call used that time.

    `allowed` is the time the caller gave the call, `elapsed` the time the call took on the caller's clock.
    A shorter outer deadline set `allowed` when it is below `value`; that stop is not this limit's.
    """
    if allowed >= value and elapsed >= int(allowed * 1000) / 1000:
        record(limit, value, work)


def _stop_line(value: object) -> StopLine | None:
    if not isinstance(value, dict):
        return None
    fields = cast(dict[str, object], value)
    texts = {key: fields.get(key) for key in ("time", "zone", "machine", "limit", "work")}
    number, count = fields.get("value"), fields.get("count")
    if (not all(isinstance(text, str) for text in texts.values()) or isinstance(number, bool)
            or not isinstance(number, (int, float)) or isinstance(count, bool) or not isinstance(count, int)):
        return None
    strings = cast(dict[str, str], texts)
    return {"time": strings["time"], "zone": strings["zone"], "machine": strings["machine"],
            "limit": strings["limit"], "value": float(number), "work": strings["work"], "count": count}


def _lines(text: str) -> Iterator[StopLine]:
    """The valid lines of a record; a torn or foreign line is skipped."""
    for raw in text.splitlines():
        try:
            line = _stop_line(cast(object, json.loads(raw)))
        except ValueError:
            continue
        if line is not None:
            yield line


def read_local(since: datetime) -> list[StopLine]:
    """The lines of this machine's record at or after `since`."""
    try:
        text = record_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    return [line for line in _lines(text) if datetime.fromisoformat(line["time"]) >= since]


def read_remote(alias: str, since: datetime) -> list[StopLine] | str:
    """The lines of the record on `alias`; a string says why it could not be read."""
    from scripts.mac_test import mac_transport

    command = ('"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/lib/limit_stops.py" --here --json --since '
               + shlex.quote(since.isoformat()))
    done = mac_transport.run_mac_command((), command, lambda argv: ssh_command.run(
        argv[-1], ssh_program=os.environ.get("LIMIT_STOPS_SSH") or "ssh", host=alias))
    if isinstance(done, str):
        return done
    if not isinstance(done, mac_transport.MacCommandExited) or done.status:
        return mac_transport.failure_line(done)
    return list(_lines(done.output))


def _since(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=user_zone.user_zone())


def _shown(line: StopLine) -> str:
    count = f" x{line['count']}" if line["count"] != 1 else ""
    when = user_zone.shown_time(datetime.fromisoformat(line["time"]), labeled=True)
    return f"{when}  {line['machine']}  {line['limit']}={line['value']:g}{count}  {line['work']}"


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Print the stops that limits made on each workstation.")
    _ = parser.add_argument("--since", required=True, help="ISO time; without a zone it is in the user's zone")
    _ = parser.add_argument("--here", action="store_true", help="read only this machine's record")
    _ = parser.add_argument("--json", action="store_true", help="print JSON lines")
    parsed = parser.parse_args(arguments)
    try:
        since = _since(cast(str, parsed.since))
    except ValueError as error:
        print(f"limit_stops: --since: {error}", file=sys.stderr)
        return 2
    lines = read_local(since)
    failed = False
    if not cast(bool, parsed.here):
        here = _this_machine()
        for workstation in machines.workstations():
            alias = workstation.alias
            if alias == here:
                continue
            other = read_remote(alias, since)
            if isinstance(other, str):
                print(f"{alias}: record unreadable: {other}", file=sys.stderr)
                failed = True
            else:
                lines.extend(other)
    lines.sort(key=lambda line: datetime.fromisoformat(line["time"]))
    for line in lines:
        print(json.dumps(line) if cast(bool, parsed.json) else _shown(line))
    if not lines and not cast(bool, parsed.json):
        print("no stops")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
