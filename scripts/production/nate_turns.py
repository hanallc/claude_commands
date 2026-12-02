"""Read the prompts Nate typed from the rows of a conversation file."""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
import re
from typing import cast

from scripts.agents import catch_up


@dataclass(frozen=True)
class NateWords:
    text: str
    time: datetime


# Exclude rows with these flags or keys.
NOT_TYPED_FLAGS = ("isSidechain", "isMeta", "isCompactSummary", "isSynthetic", "isVisibleInTranscriptOnly")
NOT_TYPED_KEYS = frozenset({"source", "sourceToolAssistantUUID", "sourceToolUseID", "toolUseResult",
                            "turnCompanion", "pastedContents"})
# The fields Claude Code writes in a queued_command attachment for a prompt typed during a turn.
QUEUED_PROMPT_FIELDS = frozenset({"type", "prompt", "source_uuid", "delivery_id", "commandMode", "origin",
                                  "timestamp", "humanTurn", "imagePasteIds", "inlinedImagePaths"})


def _not_typed(fields: dict[str, object]) -> bool:
    return any(fields.get(key) for key in NOT_TYPED_FLAGS) or not fields.keys().isdisjoint(NOT_TYPED_KEYS)


def typed_turn(row: object) -> Iterator[NateWords]:
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    if (fields.get("type") != "user" or fields.get("origin") != {"kind": "human"}
            or fields.get("turnOrigin") != "human" or fields.get("promptSource") not in ("typed", "queued")
            or _not_typed(fields)):
        return
    message = fields.get("message")
    moment = _zoned_timestamp(fields.get("timestamp"))
    if not isinstance(message, dict) or moment is None:
        return
    message = cast(dict[str, object], message)
    if message.get("role") != "user" or "source" in message:
        return
    yield from _prompt_words(message.get("content"), moment)


def queued_turn(row: object) -> Iterator[NateWords]:
    """Read a prompt Nate typed while the session worked.

    Claude Code writes it only as a queued_command attachment. A peer message has
    origin kind peer and isMeta, and a task result has kind task-notification, so
    neither has origin kind human with humanTurn true.
    """
    if not isinstance(row, dict):
        return
    fields = cast(dict[str, object], row)
    attachment = fields.get("attachment")
    if fields.get("type") != "attachment" or not isinstance(attachment, dict) or _not_typed(fields):
        return
    attachment = cast(dict[str, object], attachment)
    if (attachment.get("type") != "queued_command" or attachment.get("origin") != {"kind": "human"}
            or attachment.get("humanTurn") is not True or attachment.get("commandMode") != "prompt"
            or attachment.keys() - QUEUED_PROMPT_FIELDS):
        return
    row_time = _zoned_timestamp(fields.get("timestamp"))
    if row_time is None:
        return
    moment = _zoned_timestamp(attachment["timestamp"]) if "timestamp" in attachment else row_time
    if moment is None:
        return
    prompt = attachment.get("prompt")
    # Claude Code includes a delivery ID when it queues a prompt with parts.
    delivery_id = attachment.get("delivery_id")
    if isinstance(prompt, str) or (isinstance(delivery_id, str) and delivery_id):
        yield from _prompt_words(prompt, moment)


def _zoned_timestamp(stamp: object) -> datetime | None:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


def _prompt_words(content: object, moment: datetime) -> Iterator[NateWords]:
    if isinstance(content, str):
        words = content
    elif isinstance(content, list):
        parts: list[str] = []
        for part in cast(list[object], content):
            if not isinstance(part, dict):
                return
            fields = cast(dict[str, object], part)
            match fields:
                case {"type": "text", "text": str(text)} if len(fields) == 2:
                    parts.append(text)
                case {"type": "image", "source": dict()} if len(fields) == 2:
                    continue
                case _:
                    return
        words = "\n".join(parts)
    else:
        return
    if (re.search(rf"<(?:pasted_content|{catch_up.GENERATED_TAGS})(?:\s|>)", words, flags=re.I)
            or words.lstrip().startswith(catch_up.GENERATED_PREFIXES)):
        return
    yield NateWords(words, moment)
