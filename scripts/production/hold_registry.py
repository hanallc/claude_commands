"""Read the holds on worker starts from the hold registry."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import json
import os
from pathlib import Path
import sys
from typing import cast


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


def registry_path() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser() / "holds.json"


def checked_scope(value: str) -> str:
    if value in ("workers", "codex"):
        return value
    if value.startswith("account:"):
        name = value.removeprefix("account:")
        if name and not any(character.isspace() for character in name):
            return value
    raise ValueError("scope must be workers, codex, or account:<name>")


def zoned_time(value: str) -> datetime:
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
        required("id"), checked_scope(required("scope")), required("quote"), Path(required("source")),
        date.fromisoformat(required("verified_date")), zoned_time(required("start")), zoned_time(required("end")),
    )


def read_registry(path: Path) -> list[Hold]:
    try:
        entries = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return []
    if not isinstance(entries, list):
        raise ValueError("expected a list of holds")
    return [_record(entry) for entry in cast(list[object], entries)]


@dataclass(frozen=True)
class RegistryReadError:
    """The registry could not supply the active holds."""


def read_in_force(now: datetime) -> list[Hold] | RegistryReadError:
    """Read the active holds or report that the registry is unreadable."""
    path = registry_path()
    try:
        return [hold for hold in read_registry(path) if hold.start <= now < hold.end]
    except (OSError, ValueError, RecursionError) as error:
        print(f"warning: cannot read {path}: {error}", file=sys.stderr)
        return RegistryReadError()


def in_force(now: datetime) -> list[Hold]:
    """Treat an unreadable registry as an empty list for worker starts."""
    active = read_in_force(now)
    return [] if isinstance(active, RegistryReadError) else active


def blocking(kind: str, account: str, now: datetime) -> Hold | None:
    """Return the first hold that applies to this worker start."""
    scopes = {"workers", f"account:{account}"}
    if kind == "codex":
        scopes.add("codex")
    return next((hold for hold in in_force(now) if hold.scope in scopes), None)
