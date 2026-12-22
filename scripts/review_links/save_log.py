"""Record the progress of Studio saves without the form text or page token."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Literal, cast
from urllib.parse import parse_qsl

FILE = ".review-link-save-log.jsonl"
type State = Literal["stored", "applied", "refused", "kept by rule 3", "undone", "confirmed"]


@dataclass(frozen=True)
class Target:
    item: str
    action: str


def target(path: str, body: bytes) -> Target:
    """Read only routing fields. A malformed form still goes to its handler."""
    fields: dict[str, object] = {}
    try:
        if body.lstrip().startswith(b"{"):
            data = cast(object, json.loads(body))
            if isinstance(data, dict):
                fields = cast(dict[str, object], data)
        else:
            fields = dict(parse_qsl(body.decode()))
    except (ValueError, RecursionError):
        pass

    def name(*keys: str) -> str:
        for key in keys:
            value = fields.get(key)
            if isinstance(value, int):
                return str(value)
            if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_./:-]{1,256}", value):
                return value
        return ""

    item = name("studio_item", "item", "id", "image", "row_id", "row", "card", "key")
    action = name("action", "outcome", "kind") or path.partition("?")[0].rsplit("/", 1)[-1]
    return Target(item, action)


class NoBrowserDelay(Enum):
    ABSENT = "The browser did not report a delay."


@dataclass(frozen=True)
class BrowserDelay:
    pressed_ms: int
    delay_ms: int

    @classmethod
    def read(cls, pressed: str, delay: str) -> BrowserDelay | NoBrowserDelay:
        if re.fullmatch(r"[0-9]{1,16}", pressed) and re.fullmatch(r"[0-9]{1,16}", delay):
            return cls(int(pressed), int(delay))
        return NoBrowserDelay.ABSENT


def record(folder: Path, request: str, target: Target, state: State, due: float,
           browser: BrowserDelay | NoBrowserDelay = NoBrowserDelay.ABSENT) -> None:
    now = time.time()
    entry: dict[str, object] = {"time": datetime.fromtimestamp(now, UTC).isoformat(), "request_id": request,
             "item": target.item, "action": target.action, "state": state, "delay_seconds": max(0.0, now - due)}
    if isinstance(browser, BrowserDelay):
        entry.update(pressed_ms=browser.pressed_ms, delay_seconds=browser.delay_ms / 1000)
    try:
        descriptor = os.open(folder / FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
            _ = stream.write(json.dumps(entry) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        # A log failure must not cancel a durable save.
        print(f"review-links save log {request}: {error}", file=sys.stderr)
