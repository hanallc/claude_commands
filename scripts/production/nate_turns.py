"""Read the prompts Nate typed from the rows of a conversation file."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
import re
from typing import cast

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
PASTE_TAG = re.compile(r"</?pasted_content(?:\s|>|$)", re.IGNORECASE)
PASTE_BLOCK = re.compile(
    r'<pasted_content(?:\s+id="(?P<id>[^"]+)")?(?:\s[^>]*)?>'
    + rf'(?:(?!{PASTE_TAG.pattern}).)*'
    + r'</pasted_content(?:\s+id="(?P=id)")?\s*>',
    re.IGNORECASE | re.DOTALL,
)
COMMAND_ROW = re.compile(
    r"(?:(?:<command-message>(?P<name>[\w:.-]+)</command-message>)\n)?"
    + r"<command-name>/(?P<command>[\w:.-]+)</command-name>\s*"
    + r"<command-args>(?P<arguments>.*?)</command-args>",
    re.DOTALL,
)


@dataclass(frozen=True)
class NateWords:
    text: str
    time: datetime


@dataclass(frozen=True)
class TranscriptPrompt(NateWords):
    """Keep the full prompt for the record hash."""

    full_text: str


@dataclass(frozen=True)
class QueuedNateWords(TranscriptPrompt):
    source_uuid: str


@dataclass(frozen=True)
class TypedCommandWords(TranscriptPrompt):
    """A command that requires a prompt record from the typed prompt hook."""


# Exclude rows with these flags or keys.
NOT_TYPED_FLAGS = ("isSidechain", "isMeta", "isCompactSummary", "isSynthetic", "isVisibleInTranscriptOnly")
NOT_TYPED_KEYS = frozenset({"source", "sourceToolAssistantUUID", "sourceToolUseID", "toolUseResult",
                            "turnCompanion"})
# The fields Claude Code writes in a queued_command attachment for a prompt typed during a turn.
QUEUED_PROMPT_FIELDS = frozenset({"type", "prompt", "source_uuid", "delivery_id", "commandMode", "origin",
                                  "timestamp", "humanTurn", "imagePasteIds", "inlinedImagePaths"})


def _not_typed(fields: dict[str, object]) -> bool:
    return any(fields.get(key) for key in NOT_TYPED_FLAGS) or not fields.keys().isdisjoint(NOT_TYPED_KEYS)


def human_user_prompt(fields: dict[str, object]) -> bool:
    """Identify a human turn before reading its words."""
    return (fields.get("type") == "user" and fields.get("origin") == {"kind": "human"}
            and fields.get("turnOrigin") == "human" and not _not_typed(fields))


def typed_turn(row: object) -> Iterator[TranscriptPrompt]:
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    if not human_user_prompt(fields):
        return
    message = fields.get("message")
    moment = _timestamp(fields.get("timestamp"), all_ages=False)
    if not isinstance(message, dict) or moment is None:
        return
    message = cast(dict[str, object], message)
    if message.get("role") != "user" or "source" in message:
        return
    content = message.get("content")
    if isinstance(content, str) and (command := COMMAND_ROW.fullmatch(content)):
        if fields.get("promptSource") != "typed" and "promptSource" in fields:
            return
        name, slash_name, arguments = command.group("name", "command", "arguments")
        if name in (None, slash_name) and (words := typed_words(arguments)):
            yield TypedCommandWords(words, moment, f"/{slash_name} {arguments}")
        return
    if fields.get("promptSource") in ("typed", "queued"):
        yield from _prompt_words(content, moment)


def human_queue_attachment(fields: dict[str, object]) -> dict[str, object] | None:
    """Identify a queued human turn before reading its words."""
    attachment = fields.get("attachment")
    if fields.get("type") != "attachment" or not isinstance(attachment, dict) or _not_typed(fields):
        return None
    attachment = cast(dict[str, object], attachment)
    if (attachment.get("type") == "queued_command" and attachment.get("origin") == {"kind": "human"}
            and attachment.get("humanTurn") is True and attachment.get("commandMode") == "prompt"):
        return attachment
    return None


def queued_turn(row: object, *, all_ages: bool = False) -> Iterator[QueuedNateWords]:
    """Read the human prompt in a queued_command attachment."""
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    attachment = human_queue_attachment(fields)
    if (attachment is None or attachment.keys() - QUEUED_PROMPT_FIELDS
            or (all_ages and "pastedContents" in fields)):
        return
    row_time = _timestamp(fields.get("timestamp"), all_ages=all_ages)
    if row_time is None:
        return
    moment = _timestamp(attachment["timestamp"], all_ages=all_ages) if "timestamp" in attachment else row_time
    if moment is None:
        return
    prompt = attachment.get("prompt")
    # Claude Code includes a delivery ID when it queues a prompt with parts.
    delivery_id = attachment.get("delivery_id")
    source_uuid = attachment.get("source_uuid")
    if isinstance(prompt, str) or (isinstance(delivery_id, str) and delivery_id):
        for words in _prompt_words(prompt, moment, all_ages=all_ages):
            yield QueuedNateWords(words.text, words.time, words.full_text,
                                  source_uuid if isinstance(source_uuid, str) else "")


def absorbed_command(fields: dict[str, object]) -> str:
    command = fields.get("commandUuid")
    if (fields.get("type") == "queue-operation" and fields.get("operation") == "remove"
            and fields.get("reason") == "absorbed_mid_turn" and isinstance(command, str)):
        return command
    return ""


def row_time(fields: dict[str, object]) -> datetime | None:
    return _timestamp(fields.get("timestamp"), all_ages=False)


def transcript_prompts(rows: Iterable[object], *, all_ages: bool) -> Iterator[TranscriptPrompt]:
    """Read display prompts or prompts that qualify for a ledger check in either row order."""
    if all_ages:
        for row in rows:
            yield from _display_typed_turn(row)
            yield from queued_turn(row, all_ages=True)
        return

    absorbed: set[str] = set()
    pending: dict[str, list[QueuedNateWords]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        fields = cast(dict[str, object], row)
        if command := absorbed_command(fields):
            absorbed.add(command)
            yield from pending.pop(command, ())
            continue
        yield from typed_turn(fields)
        for words in queued_turn(fields):
            if words.source_uuid in absorbed:
                yield words
            elif words.source_uuid:
                pending.setdefault(words.source_uuid, []).append(words)


def _display_typed_turn(row: object) -> Iterator[TranscriptPrompt]:
    """Keep typed prompts from before Claude Code added provenance fields."""
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    if (fields.get("type") != "user" or any(fields.get(key) for key in NOT_TYPED_FLAGS)
            or "sourceToolAssistantUUID" in fields):
        return
    moment = _timestamp(fields.get("timestamp"), all_ages=True)
    message = fields.get("message")
    if moment is None or not isinstance(message, dict):
        return
    content = cast(dict[str, object], message).get("content")
    if isinstance(content, list):
        parts = [cast(dict[str, object], part) for part in cast(list[object], content) if isinstance(part, dict)]
        if any(part.get("type") == "tool_result" for part in parts):
            return
        content = "\n".join(part_text for part in parts
                            if part.get("type") == "text" and isinstance(part_text := part.get("text"), str))
    if isinstance(content, str) and (words := typed_words(content, all_ages=True)):
        yield TranscriptPrompt(words, moment, content)


def _timestamp(stamp: object, *, all_ages: bool) -> datetime | None:
    if not isinstance(stamp, str) or (all_ages and re.search(r"[T ]\d{2}", stamp) is None):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if all_ages or moment.utcoffset() is not None else None


def prompt_text(content: object) -> str | None:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in cast(list[object], content):
            if not isinstance(part, dict):
                return None
            fields = cast(dict[str, object], part)
            match fields:
                case {"type": "text", "text": str(text)} if len(fields) == 2:
                    parts.append(text)
                case {"type": "image", "source": dict()} if len(fields) == 2:
                    continue
                case _:
                    return None
        return "\n".join(parts)
    return None


def _prompt_words(content: object, moment: datetime, *, all_ages: bool = False) -> Iterator[TranscriptPrompt]:
    if (words := prompt_text(content)) is None:
        return
    checked = typed_words(words, all_ages=all_ages)
    if checked or (not all_ages and not words):
        yield TranscriptPrompt(checked, moment, words)


def typed_words(text: str, *, all_ages: bool = False) -> str:
    """Return the words to display or use as a quote."""
    start = text.lstrip()
    if start.startswith(GENERATED_PREFIXES):
        return ""
    if all_ages:
        if GENERATED_START.match(start):
            return ""
        text = GENERATED_BLOCK.sub("", text)
        stripped = text.strip()
        return "" if not stripped or EMPTY_PASTE.fullmatch(stripped) else text
    if re.search(rf"<(?:{GENERATED_TAGS})(?:\s|>)", text, flags=re.I):
        return ""
    if PASTE_TAG.search(text) is None:
        return text
    words = PASTE_BLOCK.sub("\n", text)
    if PASTE_TAG.search(words) or words.lstrip().startswith(GENERATED_PREFIXES):
        return ""
    return words if words.strip() else ""
