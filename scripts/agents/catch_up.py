#!/usr/bin/env python3
"""Print the last blocks of a saved Claude or Codex conversation.

Usage: catch_up.py NATIVE_ID [--blocks N] [--chars N]
       catch_up.py NATIVE_ID --since-compaction [--chars N]
       catch_up.py NATIVE_ID --user-prompts --near ISO_TIME [--minutes N]

The defaults and the tool line length come from config/catch_up.conf.

NATIVE_ID is `session:<id>`, `codex:<id>` or an id alone. An id alone selects the
newest transcript of either family. A block is one user message, assistant message,
tool call or tool result. A tool block is one shortened line. A Claude compaction
summary is one block. A Codex compaction summary is encrypted, so only its time shows.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
import json
from pathlib import Path
import re
import sys
from typing import BinaryIO, cast

from scripts.lib import conf, transcripts

CODEX_FOLDERS = ("sessions", "archived_sessions")
TIME_FORMAT = "%m-%d %H:%M:%S"
GENERATED_TAGS = "|".join((
    "system-reminder", "task-notification", "agent-message", "cross-session-message", "teammate-message",
    "environment_context",
    "hook-output", "local-command-caveat", "local-command-stdout", "local-command-stderr",
))
GENERATED_BLOCK = re.compile(rf"<(?P<tag>{GENERATED_TAGS})(?:\s[^>]*)?>.*?</(?P=tag)>", re.DOTALL)
GENERATED_START = re.compile(rf"^<(?:{GENERATED_TAGS})(?:\s|>)")
GENERATED_PREFIXES = (
    "# AGENTS.md instructions\n", "Another Claude session sent a message", "[Cross-session ",
    "[SYSTEM NOTIFICATION", "Your claude.ai usage limit has reset.", "UserPromptSubmit hook ",
    "SessionStart hook ",
)
EMPTY_PASTE = re.compile(r'<pasted_content(?: id="(?P<id>[^"]+)")?>\s*</pasted_content(?: id="(?P=id)")?>')


@dataclass(frozen=True)
class Block:
    at: str
    label: str
    text: str
    one_line: bool = False


class NoSavedTranscript(LookupError):
    """No account on this machine holds a transcript for the native id."""


def find_transcript(native_id: str) -> Path:
    """Find the newest saved transcript; ValueError names an address that is not a native id."""
    from scripts.message import session_records

    kind, _, identity = native_id.rpartition(":")
    if kind not in ("", "session", "codex") or not re.fullmatch(r"[\w-]+", identity):
        raise ValueError(f"{native_id!r} is not session:<id>, codex:<id> or an id")
    paths: list[Path] = []
    if kind != "codex":
        paths.extend(session_records.transcript_locations(identity))
    if kind != "session":
        paths.extend(path for home in transcripts.codex_transcript_homes() for folder in CODEX_FOLDERS
                     for path in transcripts.transcript_paths(home / folder, f"**/*{identity}.jsonl"))
    if not paths:
        raise NoSavedTranscript(f"no saved transcript for {native_id}")
    return max(transcripts.distinct_files(paths), key=lambda path: path.stat().st_mtime)


def _fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _parts(value: object) -> list[dict[str, object]]:
    return [_fields(part) for part in cast(list[object], value)] if isinstance(value, list) else []


def _clean_prompt(text: str) -> str:
    start = text.lstrip()
    if GENERATED_START.match(start) or start.startswith(GENERATED_PREFIXES):
        return ""
    text = GENERATED_BLOCK.sub("", text)
    stripped = text.strip()
    return "" if not stripped or EMPTY_PASTE.fullmatch(stripped) else text


def _text(content: object, kinds: tuple[str, ...], *, clean_prompt_parts: bool = False) -> str:
    """Join the text parts of one message."""
    parts: Iterable[str] = (content,) if isinstance(content, str) else (
        text for part in _parts(content)
        if part.get("type") in kinds and isinstance(text := part.get("text"), str)
    )
    if clean_prompt_parts:
        return "\n".join(text for part in parts if (text := _clean_prompt(part)))
    return "\n".join(parts)


def _is_codex_compaction(kind: object, payload: dict[str, object]) -> bool:
    return kind == "compacted" or (bool(payload) and (
        payload.get("type") in ("compacted", "contextCompaction")
        or _fields(payload.get("item")).get("type") == "contextCompaction"
    ))


def _codex_blocks(at: str, payload: dict[str, object], *, user_prompts: bool) -> Iterator[Block]:
    item = payload.get("type")
    role = payload.get("role")
    if item == "message" and role in ("user", "assistant"):
        yield Block(at, str(role), _text(payload.get("content"), ("input_text", "output_text"),
                                        clean_prompt_parts=user_prompts and role == "user"))
    elif item in ("custom_tool_call", "function_call"):
        detail = payload.get("input", payload.get("arguments"))
        yield Block(at, f"tool {payload.get('name')}", detail if isinstance(detail, str) else "", one_line=True)
    elif item in ("custom_tool_call_output", "function_call_output"):
        yield Block(at, "result", _text(payload.get("output"), ("input_text", "output_text")), one_line=True)


def _claude_blocks(at: str, record: dict[str, object], *, user_prompts: bool) -> Iterator[Block]:
    if record.get("isSidechain") or record.get("isMeta"):
        return
    content = _fields(record.get("message")).get("content")
    if record.get("type") == "assistant":
        for part in _parts(content):
            if part.get("type") == "text" and isinstance(text := part.get("text"), str):
                yield Block(at, "assistant", text)
            elif part.get("type") == "tool_use":
                yield Block(at, f"tool {part.get('name')}", json.dumps(part.get("input"), ensure_ascii=False),
                            one_line=True)
        return
    if record.get("isCompactSummary"):
        yield Block(at, "compaction summary", _text(content, ("text",)))
        return
    text = _text(content, ("text",))
    if user_prompts:
        text = _clean_prompt(text)
    if text:
        yield Block(at, "user", text)
    for part in _parts(content):
        if part.get("type") == "tool_result":
            yield Block(at, "result", _text(part.get("content"), ("text",)), one_line=True)


def _read_record(line: bytes) -> dict[str, object]:
    try:
        return _fields(cast(object, json.loads(line)))
    except ValueError:
        return {}


def record_blocks(line: bytes, *, user_prompts: bool = False) -> Iterator[Block]:
    """Read the blocks of one transcript line of either family."""
    record = _read_record(line)
    at = record.get("timestamp")
    at = at if isinstance(at, str) else ""
    kind = record.get("type")
    payload = _fields(record.get("payload"))
    if _is_codex_compaction(kind, payload):
        yield Block(at, "compaction", "The Codex summary is encrypted.", one_line=True)
    elif kind == "response_item":
        yield from _codex_blocks(at, payload, user_prompts=user_prompts)
    elif kind in ("user", "assistant"):
        if user_prompts:
            content = _fields(record.get("message")).get("content")
            if (record.get("isSynthetic") or record.get("isVisibleInTranscriptOnly")
                    or "sourceToolAssistantUUID" in record
                    or any(part.get("type") == "tool_result" for part in _parts(content))):
                return
        yield from _claude_blocks(at, record, user_prompts=user_prompts)


def _nonempty_blocks(line: bytes) -> Iterator[Block]:
    return (block for block in record_blocks(line) if block.text.strip())


def _seek_full_line(stream: BinaryIO, start: int) -> int:
    _ = stream.seek(max(0, start - 1))
    if start:
        # Read the preceding newline when the window starts on a line boundary.
        _ = stream.readline()
    return stream.tell()


def last_blocks(path: Path, count: int, window: int) -> list[Block]:
    """Read from the end in windows that start at `window` bytes and double, so a large transcript is not read in full."""
    with transcripts.open_transcript(path) as stream:
        size = stream.seek(0, 2)
        while True:
            start = max(0, size - window)
            _ = _seek_full_line(stream, start)
            found: deque[Block] = deque(maxlen=count)
            for line in stream:
                found.extend(_nonempty_blocks(line))
            if len(found) == count or not start:
                return list(found)
            window *= 2


def _is_compaction_line(line: bytes) -> bool:
    # A JSON Unicode escape can hide a marker.
    if not (b'"compacted"' in line or b'"contextCompaction"' in line or b'"compact_boundary"' in line
            or b'"isCompactSummary"' in line or b"\\u00" in line):
        return False
    record = _read_record(line)
    kind = record.get("type")
    if _is_codex_compaction(kind, _fields(record.get("payload"))):
        return True
    if record.get("isSidechain"):
        return False
    if kind == "system":
        return record.get("subtype") == "compact_boundary"
    return kind == "user" and not record.get("isMeta") and bool(record.get("isCompactSummary"))


def _backward_windows(stream: BinaryIO, end: int, window: int) -> Iterator[tuple[int, int]]:
    """Seek to each backward window and yield the bounds of its unread part."""
    unsearched_end = end
    while True:
        start = max(0, end - window)
        first_full_line = _seek_full_line(stream, start)
        yield first_full_line, unsearched_end
        if not start:
            return
        unsearched_end = first_full_line
        window *= 2


def _last_compaction_offset(stream: BinaryIO, window: int) -> int:
    """Return the last compaction offset, or zero if the transcript has none."""
    size = stream.seek(0, 2)
    for position, unsearched_end in _backward_windows(stream, size, window):
        compaction_offset = 0
        while position < unsearched_end and (line := stream.readline()):
            if _is_compaction_line(line):
                compaction_offset = position
            position += len(line)
        if compaction_offset:
            return compaction_offset
    return 0


def _blocks_before_compaction(stream: BinaryIO, compaction_offset: int, count: int, window: int) -> list[Block]:
    """Read at most count blocks before the compaction."""
    found: list[Block] = []
    for position, unsearched_end in _backward_windows(stream, compaction_offset, window):
        earlier: deque[Block] = deque(maxlen=count - len(found))
        while position < unsearched_end and (line := stream.readline()):
            earlier.extend(_nonempty_blocks(line))
            position += len(line)
        found[:0] = earlier
        if len(found) == count:
            break
    return found


def blocks_since_compaction(path: Path, count: int, window: int) -> list[Block]:
    """Read from the last compaction and add earlier blocks if the read is short."""
    with transcripts.open_transcript(path) as stream:
        compaction_offset = _last_compaction_offset(stream, window)
        _ = stream.seek(compaction_offset)
        found = [block for line in stream for block in _nonempty_blocks(line)]
        if compaction_offset and len(found) < count:
            found[:0] = _blocks_before_compaction(stream, compaction_offset, count - len(found), window)
        return found


def _utc_time(value: str, zone: tzinfo) -> datetime:
    if re.search(r"[T ]\d{2}", value) is None:
        raise ValueError("expected a date and time")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(timezone.utc)


def _prompts_near(path: Path, near: datetime, minutes: int, zone: tzinfo) -> Iterator[tuple[datetime, str]]:
    with transcripts.open_transcript(path) as stream:
        for line in stream:
            for block in record_blocks(line, user_prompts=True):
                if block.label != "user":
                    continue
                try:
                    at = _utc_time(block.at, zone)
                except (ValueError, OverflowError):
                    continue
                if abs(at - near).total_seconds() / 60 > minutes:
                    continue
                if text := block.text.strip():
                    yield at, text


def render(block: Block, chars: int, tool_chars: int, zone: tzinfo) -> str:
    try:
        shown = datetime.fromisoformat(block.at).astimezone(zone).strftime(TIME_FORMAT)
    except ValueError:
        shown = block.at or "no time"
    if block.one_line:
        text = " ".join(block.text.split())
        return f"[{shown}] {block.label}: {text[:tool_chars]}{'…' if len(text) > tool_chars else ''}"
    text = block.text.strip()
    if len(text) > chars:
        text = f"{text[:chars]}\n[{len(text) - chars} more characters]"
    return f"\n[{shown}] {block.label}\n{text}"


def main(arguments: list[str] | None = None) -> int:
    from scripts.lib.user_zone import user_zone

    parser = argparse.ArgumentParser(prog="catch_up.py", description="Read a saved conversation.")
    _ = parser.add_argument("native_id", metavar="NATIVE_ID")
    _ = parser.add_argument("--blocks", type=int, help="blocks to print (default: blocks in config/catch_up.conf)")
    _ = parser.add_argument("--chars", type=int,
                            help="characters kept in one message (default: message_chars in config/catch_up.conf)")
    _ = parser.add_argument("--since-compaction", action="store_true",
                            help="print from the last compaction and add earlier blocks if needed")
    _ = parser.add_argument("--user-prompts", action="store_true", help="print only typed user prompts near a time")
    _ = parser.add_argument("--near", metavar="ISO_TIME", help="center time for --user-prompts")
    _ = parser.add_argument("--minutes", type=int,
                            help="minutes on each side of --near (default: near_minutes in config/catch_up.conf)")
    options = parser.parse_args(arguments)
    native_id = cast(str, options.native_id)
    given_blocks, given_chars = cast(int | None, options.blocks), cast(int | None, options.chars)
    since_compaction = cast(bool, options.since_compaction)
    user_prompts = cast(bool, options.user_prompts)
    near_text, minutes = cast(str | None, options.near), cast(int | None, options.minutes)
    near: datetime | None = None
    zone = user_zone()
    if user_prompts:
        if near_text is None:
            parser.error("--user-prompts requires --near ISO_TIME")
        if given_blocks is not None or given_chars is not None:
            parser.error("--blocks and --chars cannot be used with --user-prompts")
        if minutes is not None and minutes < 0:
            parser.error("--minutes must be zero or more")
        try:
            near = _utc_time(near_text, zone)
        except (ValueError, OverflowError):
            parser.error(f"--near requires an ISO time, for example 2026-11-24T13:30:00-08:00 (got {near_text!r})")
    elif near_text is not None or minutes is not None:
        parser.error("--near and --minutes require --user-prompts")
    if (given_blocks is not None and given_blocks < 1) or (given_chars is not None and given_chars < 1):
        parser.error("--blocks and --chars must be 1 or more")
    try:
        path = find_transcript(native_id)
    except ValueError as error:
        parser.error(str(error))
    except NoSavedTranscript as error:
        print(f"catch_up.py: {error}", file=sys.stderr)
        return 1
    limits = conf.read("catch_up")
    if near is not None:
        window_minutes = limits.whole("near_minutes") if minutes is None else minutes
        for at, text in _prompts_near(path, near, window_minutes, zone):
            shown = at.astimezone(zone).strftime(TIME_FORMAT)
            print(f"[{shown}]\n{text}")
        return 0
    chars = limits.whole("message_chars") if given_chars is None else given_chars
    window = limits.whole("window_bytes")
    if since_compaction:
        found = blocks_since_compaction(path, limits.whole("blocks"), window)
    else:
        blocks = limits.whole("blocks") if given_blocks is None else given_blocks
        found = last_blocks(path, blocks, window)
    tool_chars = limits.whole("tool_chars")
    description = "" if since_compaction else "last "
    print(f"{path}: {description}{len(found)} blocks, times in {zone.key}")
    for block in found:
        print(render(block, chars, tool_chars, zone))
    return 0


if __name__ == "__main__":
    sys.exit(main())
