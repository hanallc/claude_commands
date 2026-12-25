#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Record holds on worker starts after the source verifies Nate's words."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import uuid

from scripts.list_stop.admission import admitted
from scripts.lib import atomic_file, conf, file_lock
from scripts.production import hold_registry
from scripts.production.hold_registry import Hold
from scripts.lib.user_zone import user_zone


def prompt_context(now: datetime) -> str:
    """Show the active worker holds on one prompt line."""
    active = hold_registry.read_in_force(now)
    if isinstance(active, hold_registry.RegistryReadError):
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
        if behavior_request.unrecorded_quotes(source, {quote}):
            raise ValueError(f"{source}: {behavior_request.UNRECORDED_QUOTE}")
        raise ValueError(f"{source}: the source does not verify Nate's quote")
    return verified


def _add(scope: str, quote: str, source: Path, until: str, now: datetime) -> Hold:
    end = hold_registry.zoned_time(until)
    if end <= now:
        raise ValueError("--until must be after the current time")
    max_hours = conf.read("holds").whole("max_hours")
    if end - now > timedelta(hours=max_hours):
        raise ValueError(f"--until cannot be more than {max_hours} hours from now")
    scope = hold_registry.checked_scope(scope)
    verified = _verified_date(source, quote)
    path = hold_registry.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        entries = hold_registry.read_registry(path)
        for entry in entries:
            if (entry.scope, entry.quote, entry.source, entry.end) == (scope, quote, source, end):
                atomic_file.sync_folder(path.parent)
                return entry
        entry = Hold(uuid.uuid4().hex, scope, quote, source, verified, now, end)
        _write_registry(path, [*entries, entry])
    return entry


def _end(hold_id: str, quote: str, source: Path) -> None:
    _ = _verified_date(source, quote)
    path = hold_registry.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        entries = hold_registry.read_registry(path)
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


@admitted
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
        for hold in hold_registry.in_force(now):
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
