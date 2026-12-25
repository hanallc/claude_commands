"""Record the progress of Studio saves without the form text or page token.

The line of a proved save has the short facts of its reply. They have no words.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterable, Mapping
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


def sends(folder: Path, items: frozenset[str]) -> list[str]:
    """Return the request IDs of the saves of these items, the latest first. A refused or undone send saved nothing."""
    requests: dict[str, None] = {}
    try:
        lines = (folder / FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return []
    for line in lines:
        try:
            entry = cast(dict[str, str], json.loads(line))
            item, action, request, state = (entry[name] for name in ("item", "action", "request_id", "state"))
        except (ValueError, KeyError, TypeError):
            # A damaged line can be a save of any item. Its text names it, so a later repeat gets the same answer.
            _ = requests.setdefault(hashlib.sha256(line.encode()).hexdigest()[:24])
            continue
        if item not in items or action == "read":
            continue
        if state in ("refused", "undone"):
            _ = requests.pop(request, None)
        elif state != "confirmed":
            _ = requests.setdefault(request)
    return list(reversed(requests))


@dataclass(frozen=True)
class LastRecord:
    """What the log says about one request."""

    target: Target
    state: State | Literal["none"]
    # The first store of the press. A refusal ends that run, so the next store starts a new one.
    stored: float = 0.0
    # The end of the run. A confirmation tells only that the page read it.
    result: Literal["none", "applied", "refused", "kept by rule 3", "undone"] = "none"
    # The facts of the reply that proves the save. An old line, or a line without proof, has none.
    reply: dict[str, object] | None = None

    def after(self, entry: Mapping[str, str]) -> LastRecord:
        press = Target(entry["item"], entry["action"]) if self.state == "none" else self.target
        state = cast(State, entry["state"])
        stored, result, reply = self.stored, self.result, self.reply
        if state == "stored":
            stored = stored or datetime.fromisoformat(entry["time"]).timestamp()
            result = "none" if result == "refused" else result
        elif state == "refused":
            stored, result, reply = 0.0, state, None
        elif state != "confirmed":
            result = state
            facts = cast(object, entry.get("reply"))
            reply = cast(dict[str, object], facts) if isinstance(facts, dict) else None
        elif result == "none":
            # The line of the result is missing, and it can be a refusal.
            # The page already read that result, so the press does not run again.
            result = "applied"
        return LastRecord(press, state, stored, result, reply)


def last_records(folder: Path, requests: Iterable[str]) -> dict[str, LastRecord]:
    """Return what the log says about each request. The first line of a request names its press."""
    found = dict.fromkeys(requests, LastRecord(Target("", ""), "none"))
    named = re.compile("|".join(map(re.escape, found)))
    try:
        lines = (folder / FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return found
    for line in lines:
        if not named.search(line):
            continue
        try:
            entry = cast(dict[str, str], json.loads(line))
            last = found.get(entry["request_id"])
            if last is not None:
                found[entry["request_id"]] = last.after(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return found


def end(folder: Path) -> int:
    try:
        return (folder / FILE).stat().st_size
    except OSError:
        return 0


def record(folder: Path, request: str, target: Target, state: State, due: float,
           browser: BrowserDelay | NoBrowserDelay = NoBrowserDelay.ABSENT, *, offset: int = 0,
           reply: Mapping[str, object] | None = None) -> None:
    now = time.time()
    entry: dict[str, object] = {"time": datetime.fromtimestamp(now, UTC).isoformat(), "request_id": request,
             "item": target.item, "action": target.action, "state": state, "delay_seconds": max(0.0, now - due)}
    if reply is not None:
        entry["reply"] = reply
    if isinstance(browser, BrowserDelay):
        entry.update(pressed_ms=browser.pressed_ms, delay_seconds=browser.delay_ms / 1000)
    try:
        descriptor = os.open(folder / FILE, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(descriptor, "a+b") as stream:
            if isinstance(browser, BrowserDelay):
                # A stop can leave a complete delay row before the hold changes to confirmed.
                _ = stream.seek(offset if offset <= stream.tell() else 0)
                for line in stream:
                    if request.encode() not in line:
                        continue
                    try:
                        row = cast(dict[str, object], json.loads(line))
                    except ValueError:
                        continue
                    if row.get("request_id") == request and row.get("state") == "confirmed":
                        os.fsync(stream.fileno())
                        return
            _ = stream.write(json.dumps(entry).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        if isinstance(browser, BrowserDelay):
            raise
        # A log failure must not cancel a durable save.
        print(f"review-links save log {request}: {error}", file=sys.stderr)
