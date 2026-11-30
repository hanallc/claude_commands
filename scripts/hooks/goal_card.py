"""Supply context and clear compaction markers for Codex prompts."""

from __future__ import annotations

try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from scripts.production import staff


def context(record: staff.StaffSnapshot, *, is_typed: Callable[[], bool]) -> str:
    """Read the ready card for an active producer's typed prompt."""
    from scripts.production import staff

    producers = staff.active(record, "producer")
    if not producers:
        return ""
    try:
        if not is_typed():
            return ""
        from scripts.production import goal

        return goal.read_card(producers[0].id)
    except (OSError, ValueError, RecursionError):
        return ""


def holds_context(session_id: str, *, record: staff.StaffSnapshot) -> str:
    """Show the worker holds for a unit director or showrunner."""
    from scripts.hooks import conversation_pause

    try:
        if not conversation_pause.is_showrunner_or_unit_director(session_id, record=record):
            return ""
        from scripts.production import holds

        return holds.prompt_context(datetime.now(timezone.utc))
    except (OSError, ValueError, OverflowError) as error:
        print(f"conversation-pause: holds: {error}", file=sys.stderr)
        return ""


def _session_fields(session_id: str) -> dict[str, object] | None:
    """Find the current session in the local staff record."""
    path = os.path.expanduser(os.environ.get("STAFF_FILE") or "~/.local/state/staff/staff.json")
    try:
        with open(path, encoding="utf-8") as record:
            value = cast(object, json.load(record))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    document = cast(dict[str, object], value)
    schema, rows = document.get("schema"), document.get("rows")
    if type(schema) is not int or schema not in (1, 2) or not isinstance(rows, list):
        return None
    for entry in cast(list[object], rows):
        if isinstance(entry, dict):
            fields = cast(dict[str, object], entry)
            if fields.get("current_session", fields.get("id")) == session_id:
                return fields if "retired_producer" not in fields else None
    return None


def _emit_context(text: str) -> None:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": text,
    }}))


def main() -> None:
    """Clear the compaction marker and add the prompt context."""
    try:
        value = cast(object, json.load(sys.stdin))
    except (ValueError, RecursionError):
        return
    if not isinstance(value, dict):
        return
    payload = cast(dict[str, object], value)
    session_id, prompt = payload.get("session_id"), payload.get("prompt")
    if not isinstance(session_id, str) or not session_id:
        return
    try:
        from scripts.hooks.compaction_marker import clear

        clear(session_id)
    except (OSError, ValueError):
        pass
    if payload.get("hook_event_name") != "UserPromptSubmit":
        return
    fields = _session_fields(session_id)
    if fields is None or ("paused" not in fields and fields.get("kind") not in ("producer", "showrunner", "unit")):
        return

    from scripts.hooks import conversation_pause
    from scripts.production import staff

    try:
        record = staff.StaffSnapshot((staff.StaffRow.from_json(fields),))
    except (OSError, ValueError, RecursionError):
        return
    paused = conversation_pause.director_turn(session_id, record=record) is conversation_pause.DirectorTurn.HOLD
    if "agent_id" in payload or not isinstance(prompt, str):
        if paused:
            _emit_context(conversation_pause.DIRECTOR_HOLD_CONTEXT)
        return

    def is_typed() -> bool:
        source = conversation_pause.prompt_source(
            prompt,
            conversation_pause.scheduled_senders,
            lambda: conversation_pause.read_scheduled_prompts(session_id),
        )
        if source is conversation_pause.PromptSource.SCHEDULED:
            conversation_pause.consume_scheduled_prompt(session_id, prompt)
        # Codex daemon messages carry the sender stamp on the second line.
        return (source is conversation_pause.PromptSource.TYPED
                and not prompt.partition("\n")[2].startswith("Sender native id: "))

    status_context = conversation_pause.DIRECTOR_HOLD_CONTEXT if paused else context(record, is_typed=is_typed)
    extra_context = "\n\n".join(filter(None, (status_context, holds_context(session_id, record=record))))
    if extra_context:
        _emit_context(extra_context)


if __name__ == "__main__":
    main()
