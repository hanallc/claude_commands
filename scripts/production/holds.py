#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Read and record holds on worker starts."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
import json
import os
from pathlib import Path
import sys
from typing import cast
import uuid

from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.user_zone import user_zone


@dataclass(frozen=True)
class Hold:
    """Record the verified words and times for a worker hold."""

    id: str
    scope: str
    quote: str
    source: Path
    verified_date: date
    start: datetime
    end: datetime

    def refusal(self) -> str:
        return f'a hold of nate is in force until {self.end.isoformat()}: "{self.quote}"; no worker starts'


def _registry_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "holds.json"


def _scope(value: str) -> str:
    if value in ("workers", "codex"):
        return value
    if value.startswith("account:"):
        name = value.removeprefix("account:")
        if name and not any(character.isspace() for character in name):
            return value
    raise ValueError("scope must be workers, codex, or account:<name>")


def _zoned_time(value: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("use an ISO 8601 time with a zone") from None
    if moment.utcoffset() is None:
        raise ValueError("use an ISO 8601 time with a zone")
    return moment


def _record(value: object) -> Hold:
    if not isinstance(value, dict):
        raise ValueError("expected a hold object")
    fields = cast(dict[str, object], value)

    def required(key: str) -> str:
        field = fields.get(key)
        if not isinstance(field, str) or not field.strip():
            raise ValueError(f"missing or invalid {key} in a hold")
        return field

    return Hold(
        required("id"), _scope(required("scope")), required("quote"), Path(required("source")),
        date.fromisoformat(required("verified_date")), _zoned_time(required("start")), _zoned_time(required("end")),
    )


def _read_registry(path: Path) -> list[Hold]:
    try:
        entries = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return []
    if not isinstance(entries, list):
        raise ValueError("expected a list of holds")
    return [_record(entry) for entry in cast(list[object], entries)]


class RegistryReadError(Enum):
    UNREADABLE = "the hold registry is unreadable"


def read_in_force(now: datetime) -> list[Hold] | RegistryReadError:
    """Read the active holds or report that the registry is unreadable."""
    path = _registry_path()
    try:
        return [hold for hold in _read_registry(path) if hold.start <= now < hold.end]
    except (OSError, ValueError, RecursionError) as error:
        print(f"warning: cannot read {path}: {error}", file=sys.stderr)
        return RegistryReadError.UNREADABLE


def in_force(now: datetime) -> list[Hold]:
    """Read the holds that apply at the given time."""
    active = read_in_force(now)
    return [] if active is RegistryReadError.UNREADABLE else active


def prompt_context(now: datetime) -> str:
    """Show the active worker holds on one prompt line."""
    active = read_in_force(now)
    if active is RegistryReadError.UNREADABLE:
        return ""
    reminder = "A limit on workers in a message is not valid."
    if not active:
        return f"Holds in force: none. {reminder}"
    zone = user_zone()
    parts: list[str] = []
    for hold in active:
        quote = " ".join(hold.quote.splitlines())
        end = hold.end.astimezone(zone).isoformat()
        parts.append(f'Holds in force: {hold.scope} until {end}: "{quote}"')
    return " ".join([*parts, reminder])


def blocking(kind: str, account: str, now: datetime) -> Hold | None:
    """Return the first hold that applies to this worker start."""
    scopes = {"workers", f"account:{account}"}
    if kind == "codex":
        scopes.add("codex")
    return next((hold for hold in in_force(now) if hold.scope in scopes), None)


def _write_registry(path: Path, entries: list[Hold]) -> None:
    records = [{
        "id": hold.id,
        "scope": hold.scope,
        "quote": hold.quote,
        "source": str(hold.source),
        "verified_date": hold.verified_date.isoformat(),
        "start": hold.start.isoformat(),
        "end": hold.end.isoformat(),
    } for hold in entries]
    atomic_file.write_locked_atomic(path, json.dumps(records, indent=2) + "\n", mode=0o600)


def _verified_date(source: Path, quote: str) -> date:
    from scripts.production import behavior_request

    verified = behavior_request.verified_dates(source, {quote}).get(quote)
    if verified is None:
        raise ValueError(f"{source}: the source does not verify Nate's quote")
    return verified


def _add(scope: str, quote: str, source: Path, until: str, now: datetime) -> Hold:
    end = _zoned_time(until)
    if end <= now:
        raise ValueError("--until must be after the current time")
    max_hours = conf.read("holds").whole("max_hours")
    if end - now > timedelta(hours=max_hours):
        raise ValueError(f"--until cannot be more than {max_hours} hours from now")
    scope = _scope(scope)
    verified = _verified_date(source, quote)
    path = _registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        entries = _read_registry(path)
        for entry in entries:
            if (entry.scope, entry.quote, entry.source, entry.end) == (scope, quote, source, end):
                atomic_file.sync_folder(path.parent)
                return entry
        entry = Hold(uuid.uuid4().hex, scope, quote, source, verified, now, end)
        _write_registry(path, [*entries, entry])
    return entry


def _end(hold_id: str, quote: str, source: Path) -> None:
    _ = _verified_date(source, quote)
    path = _registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        entries = _read_registry(path)
        remaining = [hold for hold in entries if hold.id != hold_id]
        if len(remaining) == len(entries):
            raise ValueError(f"{hold_id}: no hold has this id")
        _write_registry(path, remaining)


class Arguments(argparse.Namespace):
    command: str = ""
    scope: str = ""
    quote: str = ""
    source: Path = Path()
    until: str = ""
    id: str = ""


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add", allow_abbrev=False)
    _ = add.add_argument("--scope", required=True)
    _ = add.add_argument("--until", required=True)
    _ = commands.add_parser("list", allow_abbrev=False)
    end = commands.add_parser("end", allow_abbrev=False)
    _ = end.add_argument("--id", required=True)
    for command in (add, end):
        _ = command.add_argument("--quote", required=True)
        _ = command.add_argument("--source", required=True, type=Path)
    args = parser.parse_args(arguments, namespace=Arguments())
    now = datetime.now(timezone.utc)
    if args.command == "list":
        for hold in in_force(now):
            print(f'{hold.id} {hold.scope} until {hold.end.isoformat()} "{hold.quote}" ({hold.source})')
        return 0
    source = args.source.expanduser().absolute()
    try:
        if args.command == "add":
            print(_add(args.scope, args.quote, source, args.until, now).id)
        else:
            _end(args.id, args.quote, source)
    except (OSError, ValueError, OverflowError) as error:
        print(f"holds.py: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
