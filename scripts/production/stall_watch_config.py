"""Share stall watch settings and prompt state access."""

from __future__ import annotations

import fcntl
import json
import math
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple, cast

from scripts.lib import conf


PROMPT_ALERT_SOURCE = "stall-watch"


def stall_watch_state_dir() -> Path:
    return Path(os.environ.get("STALL_WATCH_STATE_DIR") or Path.home() / ".local/state/stall-watch")


def finite_timestamp(value: object) -> float:
    """Read a finite JSON number as a timestamp."""
    if not isinstance(value, (float, int)) or isinstance(value, bool):
        raise ValueError("expected a finite timestamp")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("expected a finite timestamp")
    return result


class PromptObservation(NamedTuple):
    since: float
    created: float


@contextmanager
def prompt_observations_during_retirement(key: str) -> Generator[list[PromptObservation]]:
    """Keep the watcher from sending another alert while RCA retires this key."""
    state = stall_watch_state_dir()
    state.mkdir(parents=True, exist_ok=True)
    with (state / "lock").open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prompts: list[PromptObservation] = []
        for path in state.glob("*.prompt.json"):
            try:
                raw = cast(object, json.loads(path.read_text(encoding="utf-8")))
            except (FileNotFoundError, UnicodeError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            record = cast(dict[str, object], raw)
            if record.get("key") == key:
                try:
                    prompts.append(PromptObservation(finite_timestamp(record["since"]),
                                                      finite_timestamp(record.get("created", path.stat().st_mtime))))
                except (KeyError, ValueError, OverflowError) as error:
                    raise OSError(f"Cannot check for a newer prompt in {path}.") from error
        yield prompts


def watch_config(*, status_defaults: bool = False) -> dict[str, str]:
    """Read the current watch settings and recover missing status patterns when requested."""
    settings = conf.read("stall_watch")
    fields = settings.values()
    if status_defaults:
        for key in ("paused_status_pattern", "external_wait_pattern", "external_owner_pattern",
                    "holding_party_pattern", "login_limit_pattern"):
            if key not in fields:
                fields[key] = settings.text(key)
    return fields
