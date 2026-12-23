"""Active alerts: a sender records an alert when it fires, and the record ends at its clear time or on clear()."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib.atomic_file import write_text_atomic


# A sender writes a time in a text as this mark. The page shows it in the zone that the user has at the render.
TIME_MARK = re.compile(r"\[time:(\d{1,10})\]")


class ActiveFields(TypedDict):
    happened: str
    since: float
    action: str
    notice: str
    sent_to: str
    clears: str
    until: float | None


@dataclass(frozen=True)
class ActiveAlert:
    """What the page shows when the row of an active alert opens."""
    happened: str
    since: float
    action: str
    notice: str
    sent_to: str
    clears: str
    # The record ends by itself at this time; None keeps it until clear().
    until: float | None = None


def time_mark(moment: float) -> str:
    """Write a time for the text of an active alert."""
    return f"[time:{int(moment)}]"


def folder() -> Path:
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "alerts" / "active"


def _path(number: int) -> Path:
    return folder() / f"{number}.json"


def record(number: int, alert: ActiveAlert) -> None:
    """Mark alert `number` active; a later record replaces an earlier one."""
    path = _path(number)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, json.dumps(asdict(alert), indent=1) + "\n", new_file_mode=0o644)


def clear(number: int) -> None:
    try:
        _path(number).unlink()
    except FileNotFoundError:
        pass


def _read(path: Path) -> ActiveAlert | None:
    try:
        fields = cast(ActiveFields, json.loads(path.read_text(encoding="utf-8")))
        return ActiveAlert(str(fields["happened"]), float(fields["since"]), str(fields["action"]),
                           str(fields["notice"]), str(fields["sent_to"]), str(fields["clears"]),
                           None if fields.get("until") is None else float(cast(float, fields["until"])))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def current(number: int, now: float) -> ActiveAlert | None:
    """Read one active alert without scanning the alert folder."""
    alert = _read(_path(number))
    return alert if alert is not None and (alert.until is None or now < alert.until) else None


def active(now: float | None = None) -> dict[int, ActiveAlert]:
    """The alerts active now, by number. An unreadable or ended record does not count."""
    at = time.time() if now is None else now
    found: dict[int, ActiveAlert] = {}
    try:
        paths = list(folder().glob("*.json"))
    except OSError:
        return found
    for path in paths:
        if not path.stem.isdigit() or (alert := _read(path)) is None:
            continue
        if alert.until is None or at < alert.until:
            found[int(path.stem)] = alert
    return found
