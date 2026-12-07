#!/usr/bin/env python3
"""Print the last blocks of a saved Claude or Codex conversation.

Usage: catch_up.py NATIVE_ID [--blocks N] [--chars N]
       catch_up.py NATIVE_ID --user-prompts --near ISO_TIME [--minutes N]
       catch_up.py --history --help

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
from collections.abc import Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from enum import Enum
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from typing import BinaryIO, Literal, TypedDict, cast

from scripts.lib import conf, machines, transcripts
from scripts.lib.atomic_file import write_bytes_atomic
from scripts.production import staff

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


def _codex_blocks(at: str, kind: object, payload: dict[str, object], *, user_prompts: bool) -> Iterator[Block]:
    if kind == "compacted":
        yield Block(at, "compaction", "The Codex summary is encrypted.", one_line=True)
        return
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


def record_blocks(line: bytes, *, user_prompts: bool = False) -> Iterator[Block]:
    """Read the blocks of one transcript line of either family; other lines give none."""
    try:
        record = _fields(cast(object, json.loads(line)))
    except ValueError:
        return
    at = record.get("timestamp")
    at = at if isinstance(at, str) else ""
    kind = record.get("type")
    if kind in ("response_item", "compacted"):
        yield from _codex_blocks(at, kind, _fields(record.get("payload")), user_prompts=user_prompts)
    elif kind in ("user", "assistant"):
        if user_prompts:
            content = _fields(record.get("message")).get("content")
            if (record.get("isSynthetic") or record.get("isVisibleInTranscriptOnly")
                    or "sourceToolAssistantUUID" in record
                    or any(part.get("type") == "tool_result" for part in _parts(content))):
                return
        yield from _claude_blocks(at, record, user_prompts=user_prompts)


def last_blocks(path: Path, count: int, window: int) -> list[Block]:
    """Read from the end in windows that start at `window` bytes and double, so a large transcript is not read in full."""
    with transcripts.open_transcript(path) as stream:
        size = stream.seek(0, 2)
        while True:
            start = max(0, size - window)
            _ = stream.seek(start)
            if start:
                # The window can start inside a line.
                _ = stream.readline()
            found: deque[Block] = deque(maxlen=count)
            for line in stream:
                found.extend(block for block in record_blocks(line) if block.text.strip())
            if len(found) == count or not start:
                return list(found)
            window *= 2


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

    arguments = sys.argv[1:] if arguments is None else arguments
    if arguments[:1] == ["--history"]:
        return history_main(arguments[1:])
    parser = argparse.ArgumentParser(prog="catch_up.py", description="Read a saved conversation.")
    _ = parser.add_argument("native_id", metavar="NATIVE_ID")
    _ = parser.add_argument("--blocks", type=int, help="blocks to print (default: blocks in config/catch_up.conf)")
    _ = parser.add_argument("--chars", type=int,
                            help="characters kept in one message (default: message_chars in config/catch_up.conf)")
    _ = parser.add_argument("--user-prompts", action="store_true", help="print only typed user prompts near a time")
    _ = parser.add_argument("--near", metavar="ISO_TIME", help="center time for --user-prompts")
    _ = parser.add_argument("--minutes", type=int,
                            help="minutes on each side of --near (default: near_minutes in config/catch_up.conf)")
    options = parser.parse_args(arguments)
    native_id = cast(str, options.native_id)
    given_blocks, given_chars = cast(int | None, options.blocks), cast(int | None, options.chars)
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
    blocks = limits.whole("blocks") if given_blocks is None else given_blocks
    chars = limits.whole("message_chars") if given_chars is None else given_chars
    found = last_blocks(path, blocks, limits.whole("window_bytes"))
    tool_chars = limits.whole("tool_chars")
    print(f"{path}: last {len(found)} blocks, times in {zone.key}")
    for block in found:
        print(render(block, chars, tool_chars, zone))
    return 0


def _history_id(value: str) -> transcripts.ManifestId:
    host, _, digest = value.partition(":")
    try:
        return transcripts.ManifestId(host, digest)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected HOST:DIGEST") from error


def _id_text(identity: transcripts.ManifestId) -> str:
    return f"{identity.host}:{identity.digest}"


def _history_ssh(store: transcripts.HistoryStore, host: str, arguments: list[str]) -> list[str]:
    alias = machines.machine_alias(host)
    if isinstance(alias, machines.MachineNameRefused):
        raise ValueError(alias.reason)
    script = '"$HOME/.claude/scripts/lib/py" "$HOME/.claude/scripts/agents/catch_up.py" --history'
    if not store.uses_account_root:
        script += " --require-private-store"
    return ["ssh", "-o", "BatchMode=yes", alias.alias, f"{script} {shlex.join(arguments)}"]


def _history_call(store: transcripts.HistoryStore, host: str, arguments: list[str], data: bytes = b"") -> bytes:
    return subprocess.run(_history_ssh(store, host, arguments), input=data, stdout=subprocess.PIPE,
                          check=True).stdout


def check_remote_history_source(store: transcripts.HistoryStore, identity: transcripts.ManifestId) -> None:
    """Ask the source host whether it still has the required files."""
    try:
        _ = _history_call(store, identity.host, ["check-source", _id_text(identity)])
    except subprocess.CalledProcessError as error:
        if error.returncode == 4:
            raise transcripts.HistorySourceDeleted(f"required history file is missing on {identity.host}") from error
        raise


def _load_history_lineage(store: transcripts.HistoryStore, head: transcripts.ManifestId) -> None:
    current: transcripts.ManifestId | transcripts.FirstTranscript = head
    visited: set[transcripts.ManifestId] = set()
    while isinstance(current, transcripts.ManifestId):
        if current in visited:
            raise transcripts.HistoryGap(f"history manifest cycle at {_id_text(current)}")
        visited.add(current)
        try:
            manifest = store.load_manifest(current)
        except transcripts.HistoryGap as error:
            if current.host == store.host or not isinstance(error.__cause__, FileNotFoundError):
                raise
            data = _history_call(store, current.host, ["manifest", _id_text(current)])
            store.import_manifest(current, data)
            manifest = store.load_manifest(current)
        current = manifest.predecessor


@contextmanager
def _read_remote_pages(store: transcripts.HistoryStore, identity: transcripts.ManifestId,
                       extents: tuple[transcripts.TranscriptExtent, ...]
                       ) -> Generator[BinaryIO]:
    data = json.dumps([extent.offset for extent in extents]).encode("utf-8")
    with tempfile.TemporaryFile() as request:
        _ = request.write(data)
        _ = request.seek(0)
        with subprocess.Popen(_history_ssh(store, identity.host, ["export", _id_text(identity)]),
                              stdin=request, stdout=subprocess.PIPE) as process:
            assert process.stdout is not None
            try:
                yield cast(BinaryIO, process.stdout)
            except BaseException:
                process.kill()
                raise
            status = process.wait()
            if status == 4:
                raise transcripts.HistorySourceDeleted(f"required history file is missing on {identity.host}")
            if status:
                raise subprocess.CalledProcessError(status, process.args)


def retain_history(store: transcripts.HistoryStore, member: str, head: transcripts.ManifestId) -> None:
    """Publish the reference on every source host before replacing the session."""
    _load_history_lineage(store, head)
    lineage = store.lineage(head)
    hosts = {identity.host for identity, _ in lineage}
    if hosts - {store.host}:
        data = b"\n".join(manifest.to_bytes() for _, manifest in lineage)
        for host in sorted(hosts - {store.host}):
            _ = _history_call(store, host, ["pin-local", _id_text(head), member], data)
    store.publish_reference(member, head)


def release_history(store: transcripts.HistoryStore, member: str, head: transcripts.ManifestId) -> None:
    """Release the reference after the member or operation finishes with it."""
    _load_history_lineage(store, head)
    hosts = {identity.host for identity, _ in store.lineage(head)}
    for host in sorted(hosts - {store.host}):
        _ = _history_call(store, host, ["release-local", _id_text(head), member])
    store.remove_reference(member, head)


def prepare_takeover(store: transcripts.HistoryStore, head: transcripts.ManifestId, member: str,
                     access: str) -> transcripts.StagedHistory:
    """Protect the sources and stage the history before starting a proof-only session."""
    retain_history(store, member, head)
    return store.stage(head, access, transfer=partial(_read_remote_pages, store))


@dataclass(frozen=True)
class TakeoverEvidence:
    path: Path
    digest: str

    def verify(self, page_bytes: int) -> None:
        with self.path.open("rb") as stream:
            actual = sha256()
            while chunk := stream.read(page_bytes):
                actual.update(chunk)
        if actual.hexdigest() != self.digest:
            raise transcripts.HistoryGap(f"takeover evidence changed at {self.path}")


@dataclass(frozen=True)
class TakeoverReader:
    member: staff.StaffId
    family: Literal["claude", "codex"]
    native_id: str


@dataclass(frozen=True)
class ReadRequest:
    call_id: str
    path: Path
    line: int


@dataclass(frozen=True)
class ReadResponse:
    call_id: str
    content: str


@dataclass(frozen=True)
class TakeoverPassage:
    manifest: transcripts.ManifestId
    offset: int
    size: int


@dataclass(frozen=True)
class TakeoverProof:
    """Identify the reader and the work to resume."""

    reader: TakeoverReader
    work: tuple[TakeoverEvidence, ...]
    receipts: tuple[TakeoverEvidence, ...]
    passages: tuple[TakeoverPassage, ...]


class HistoryTransport(Enum):
    CONFIGURED_HOSTS = "configured history hosts"


def _read_request(call_id: object, fields: dict[str, object]) -> Iterator[ReadRequest]:
    name = fields.get("file_path", fields.get("path"))
    line = fields.get("offset", 1)
    if (isinstance(call_id, str) and call_id and isinstance(name, str) and Path(name).is_absolute()
            and type(line) is int and line >= 1):
        yield ReadRequest(call_id, Path(name), line)


def _claude_reads(record: dict[str, object], native_id: str) -> Iterator[ReadRequest | ReadResponse]:
    if record.get("sessionId") != native_id:
        return
    parts = _parts(_fields(record.get("message")).get("content"))
    for part in parts:
        if (record.get("type") == "assistant" and part.get("type") == "tool_use" and part.get("name") == "Read"):
            yield from _read_request(part.get("id"), _fields(part.get("input")))
        elif (record.get("type") == "user" and part.get("type") == "tool_result" and not part.get("is_error")
              and isinstance(call_id := part.get("tool_use_id"), str)):
            yield ReadResponse(call_id, _text(part.get("content"), ("text",)))


def _codex_reads(item: dict[str, object]) -> Iterator[ReadRequest | ReadResponse]:
    call_id = item.get("call_id")
    kind = item.get("type")
    if kind in ("function_call", "custom_tool_call") and item.get("name") in ("Read", "read_file"):
        args = item.get("arguments", item.get("input"))
        if isinstance(args, str):
            yield from _read_request(call_id, _fields(cast(object, json.loads(args))))
    elif (kind in ("function_call_output", "custom_tool_call_output") and isinstance(call_id, str)
          and not item.get("is_error") and item.get("status") not in ("failed", "incomplete")):
        output = item.get("output")
        if isinstance(output, str) and output.lstrip().startswith("{"):
            try:
                output = cast(object, json.loads(output))
            except ValueError:
                pass
        fields = _fields(output)
        if not fields.get("isError"):
            yield ReadResponse(call_id, _text(fields.get("content", output), ("text", "output_text")))


def _saved_reads(reader: TakeoverReader) -> Iterator[ReadRequest | ReadResponse]:
    kind = "session" if reader.family == "claude" else "codex"
    path = find_transcript(f"{kind}:{reader.native_id}")
    codex_session_matches = False
    for line in transcripts.transcript_lines(path):
        try:
            record = _fields(cast(object, json.loads(line)))
            if reader.family == "claude":
                yield from _claude_reads(record, reader.native_id)
            elif record.get("type") == "session_meta":
                codex_session_matches = _fields(record.get("payload")).get("id") == reader.native_id
                if not codex_session_matches:
                    raise transcripts.HistoryGap(f"destination transcript has a different native ID: {path}")
            elif codex_session_matches and record.get("type") == "response_item":
                yield from _codex_reads(_fields(record.get("payload")))
        except ValueError:
            continue


_READ_LINE = re.compile(r"^\s*L?([0-9]+)(?:\t|: ?)(.*)$", re.MULTILINE)


def _returned_page_line(request: ReadRequest, response: ReadResponse, page: transcripts.NativeHistoryPage) -> bool:
    data = page.path.read_bytes()
    if sha256(data).hexdigest() != page.read_digest:
        raise transcripts.HistoryGap(f"staged history changed at {page.path}")
    lines = data.decode("utf-8").split("\n")
    if request.line > len(lines):
        return False
    expected = lines[request.line - 1]
    return any(int(match[1]) == request.line and match[2] == expected
               for match in _READ_LINE.finditer(response.content))


def _check_reader_owner(store: transcripts.HistoryStore, reader: TakeoverReader) -> None:
    snapshot = staff.snapshot()
    owner = snapshot.by_id(reader.member)
    if owner is None or owner.current_session != reader.native_id:
        raise transcripts.HistoryGap(f"staff row {reader.member} does not own session {reader.native_id}")
    backend = staff.backend(owner)
    if isinstance(backend, staff.BackendUnavailable) or backend.family != reader.family:
        raise transcripts.HistoryGap(f"staff row {reader.member} does not own a {reader.family} session")
    machine = staff.member_machine(owner)
    if machine and machine != store.host:
        alias = machines.machine_alias(machine)
        if isinstance(alias, machines.MachineNameRefused) or alias.alias != store.host:
            raise transcripts.HistoryGap(f"staff row {reader.member} does not own a session on {store.host}")


def _passage_text(history: transcripts.StagedHistory, passage: TakeoverPassage, page_bytes: int) -> str:
    if passage.offset < 0 or not 0 < passage.size <= page_bytes:
        raise ValueError("invalid takeover passage range")
    data = bytearray()
    end = passage.offset + passage.size
    for page in history.pages:
        if (page.manifest != passage.manifest or page.extent.offset >= end
                or isinstance(page.content, transcripts.SavedToolResult)):
            continue
        start = max(0, passage.offset - page.extent.offset)
        stop = min(page.extent.size, end - page.extent.offset)
        if start >= stop:
            continue
        raw = page.raw_path.read_bytes()
        if not page.extent.matches(raw):
            raise transcripts.HistoryGap(f"staged history changed at {page.raw_path}")
        data.extend(raw[start:stop])
    if len(data) != passage.size:
        raise transcripts.HistoryGap(f"takeover passage is missing at byte {passage.offset}")
    return data.decode("utf-8", errors="backslashreplace")


def verify_takeover(store: transcripts.HistoryStore, history: transcripts.StagedHistory, proof: TakeoverProof, record: Path,
                    *, transfer: transcripts.ReadHistoryExtents | HistoryTransport = HistoryTransport.CONFIGURED_HOSTS,
                    ) -> dict[str, object]:
    """Verify the supplied evidence and save the requested page offsets."""
    if history.mode is not transcripts.HistoryViewMode.TAKEOVER:
        raise transcripts.HistoryGap("takeover proof requires sealed history")
    _check_reader_owner(store, proof.reader)
    with store.cleanup_lock():
        store.require_reference(proof.reader.member, history.head)
    page_bytes = transcripts.history_page_limits().page_bytes
    for item in (*proof.work, *proof.receipts):
        item.verify(page_bytes)
    pages = {page.path: page for page in history.pages}
    requested: dict[Path, transcripts.NativeHistoryPage] = {}
    pending: dict[str, ReadRequest] = {}
    try:
        for event in _saved_reads(proof.reader):
            if isinstance(event, ReadRequest):
                if event.path in pages:
                    pending[event.call_id] = event
            elif (request := pending.pop(event.call_id, None)) is not None:
                page = pages[request.path]
                if _returned_page_line(request, event, page):
                    requested[request.path] = page
    except NoSavedTranscript as error:
        raise transcripts.HistoryGap(str(error)) from error
    for page in history.proof_pages():
        if page.path not in requested:
            raise transcripts.HistoryGap(f"native Read evidence is missing for {page.path}")
    root = history.inventory.parent.parent.resolve()
    if record.resolve().is_relative_to(root):
        raise ValueError("save the takeover proof outside the native history view")
    packet: dict[str, object] = {
        "inventory": str(history.inventory),
        "pages_staged": len(history.pages),
        "pages_requested": [
            {"manifest": _id_text(page.manifest), "offset": page.source_offset, "path": str(page.path)}
            for page in requested.values()
        ],
        "owner": {"member": proof.reader.member, "family": proof.reader.family, "native_id": proof.reader.native_id},
        "work": [str(item.path) for item in proof.work],
        "receipts": [str(item.path) for item in proof.receipts],
        "passages": [
            {"manifest": _id_text(passage.manifest), "offset": passage.offset,
             "size": passage.size, "text": _passage_text(history, passage, page_bytes)}
            for passage in proof.passages
        ],
    }
    with store.cleanup_lock():
        store.require_reference(proof.reader.member, history.head)
        _check_reader_owner(store, proof.reader)
        read = partial(_read_remote_pages, store) if transfer is HistoryTransport.CONFIGURED_HOSTS else transfer
        store.verify_sources(history.head, read)
        write_bytes_atomic(record, json.dumps(packet).encode("utf-8"), mode=0o600)
    return packet


class _EvidenceFields(TypedDict):
    path: str
    digest: str


class _PassageFields(TypedDict):
    manifest: str
    offset: int
    size: int


class _ReaderFields(TypedDict):
    member: str
    family: Literal["claude", "codex"]
    native_id: str


class _ProofFields(TypedDict):
    reader: _ReaderFields
    work: list[_EvidenceFields]
    receipts: list[_EvidenceFields]
    passages: list[_PassageFields]


def _takeover_proof(path: Path) -> TakeoverProof:
    fields = cast(_ProofFields, json.loads(path.read_bytes()))
    reader = fields["reader"]
    return TakeoverProof(
        TakeoverReader(staff.StaffId(reader["member"]), reader["family"], reader["native_id"]),
        tuple(TakeoverEvidence(Path(item["path"]), item["digest"]) for item in fields["work"]),
        tuple(TakeoverEvidence(Path(item["path"]), item["digest"]) for item in fields["receipts"]),
        tuple(TakeoverPassage(_history_id(item["manifest"]), item["offset"], item["size"])
              for item in fields["passages"]),
    )


class HistoryArguments(TypedDict):
    require_private_store: bool
    action: str
    manifest: transcripts.ManifestId
    family: Literal["claude", "codex"]
    native_id: str
    state: transcripts.TranscriptState
    predecessor: transcripts.ManifestId | transcripts.FirstTranscript
    prefix: transcripts.ManifestId | transcripts.FreshIndex
    member: str
    access: str
    proof: Path
    record: Path


def history_main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="catch_up.py --history")
    _ = parser.add_argument("--require-private-store", action="store_true", help=argparse.SUPPRESS)
    actions = parser.add_subparsers(dest="action", required=True)
    index = actions.add_parser("index", help="index a local native transcript")
    _ = index.add_argument("family", choices=("claude", "codex"))
    _ = index.add_argument("native_id")
    _ = index.add_argument("state", type=transcripts.TranscriptState, choices=tuple(transcripts.TranscriptState))
    _ = index.add_argument("--predecessor", type=_history_id, default=transcripts.FirstTranscript.NO_PREDECESSOR)
    _ = index.add_argument("--prefix", type=_history_id, default=transcripts.FreshIndex.NO_PREFIX)
    for action in ("pin", "release", "prepare", "stage", "stage-prefix", "verify", "manifest", "export", "check-source",
                   "pin-local", "release-local"):
        command = actions.add_parser(action)
        _ = command.add_argument("manifest", type=_history_id)
        if action in ("pin", "release", "prepare", "pin-local", "release-local"):
            _ = command.add_argument("member")
        if action in ("prepare", "stage", "stage-prefix", "verify"):
            _ = command.add_argument("access")
        if action == "verify":
            _ = command.add_argument("proof", type=Path)
            _ = command.add_argument("record", type=Path)
    options = cast(HistoryArguments, cast(object, vars(parser.parse_args(arguments))))
    try:
        store = transcripts.HistoryStore(transcripts.HistoryStore.configured_root())
        if options["require_private_store"] and store.uses_account_root:
            raise ValueError("set test_history_root in the private transcript_retention.conf on this host")
        _run_history(store, options)
    except transcripts.HistorySourceDeleted as error:
        print(f"catch_up.py --history: {error}", file=sys.stderr)
        return 4
    except (argparse.ArgumentTypeError, KeyError, TypeError, ValueError, OSError, NoSavedTranscript,
            subprocess.SubprocessError) as error:
        print(f"catch_up.py --history: {error}", file=sys.stderr)
        return 1
    return 0


def _run_history(store: transcripts.HistoryStore, options: HistoryArguments) -> None:
    action = options["action"]
    if action == "index":
        address = "session" if options["family"] == "claude" else "codex"
        prefix = options["prefix"]
        source_path = (store.load_manifest(prefix).source.path if isinstance(prefix, transcripts.ManifestId)
                       else find_transcript(f"{address}:{options['native_id']}"))
        if isinstance(options["predecessor"], transcripts.ManifestId):
            _load_history_lineage(store, options["predecessor"])
        source = transcripts.TranscriptSource(store.host, options["family"], options["native_id"], source_path)
        head = store.index(source, state=options["state"], predecessor=options["predecessor"], prefix=prefix)
        print(_id_text(head))
        manifest = store.load_manifest(head)
        if options["state"] is transcripts.TranscriptState.SEALED:
            manifest.require_sealed()
        elif isinstance(manifest.coverage, transcripts.MissingTranscriptBytes):
            raise transcripts.HistoryGap(manifest.coverage.reason)
        return
    head = options["manifest"]
    if action == "manifest":
        _ = sys.stdout.buffer.write(store.load_manifest(head).to_bytes())
    elif action == "check-source":
        store.require_sources_present(head)
    elif action == "export":
        offsets = cast(list[int], json.load(sys.stdin))
        for data in store.export_extents(head, offsets):
            _ = sys.stdout.buffer.write(data)
    elif action == "pin":
        retain_history(store, options["member"], head)
    elif action == "pin-local":
        for line in sys.stdin.buffer:
            data = line.rstrip(b"\n")
            manifest = transcripts.HistoryManifest.from_bytes(data)
            store.import_manifest(transcripts.ManifestId(manifest.source.host, sha256(data).hexdigest()), data)
        store.publish_reference(options["member"], head)
    elif action == "release":
        release_history(store, options["member"], head)
    elif action == "release-local":
        store.remove_reference(options["member"], head)
    else:
        if action == "prepare":
            history = prepare_takeover(store, head, options["member"], options["access"])
        else:
            _load_history_lineage(store, head)
            mode = (transcripts.HistoryViewMode.PRESTAGE if action == "stage-prefix"
                    else transcripts.HistoryViewMode.TAKEOVER)
            history = store.stage(head, options["access"], transfer=partial(_read_remote_pages, store), mode=mode)
        if action == "verify":
            print(json.dumps(verify_takeover(store, history, _takeover_proof(options["proof"]), options["record"])))
        else:
            print(json.dumps({
                "inventory": str(history.inventory), "pages_staged": len(history.pages), "pages_requested": [],
                "proof_pages": [{"path": str(page.path), "offset": page.source_offset}
                                for page in history.proof_pages()],
            }))


if __name__ == "__main__":
    sys.exit(main())
