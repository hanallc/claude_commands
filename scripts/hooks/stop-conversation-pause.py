#!/usr/bin/env python3
"""Record when a session reply finishes during an update pause, and the prompts nate queued in the turn."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys
from typing import TypedDict, cast

from scripts.hooks.hook_budget import print_hook_error, record_path, run_hook_with_budget, scheduled_prompts_path


class ScheduledWakeup(TypedDict):
    id: str
    schedule: str
    recurring: bool
    prompt: str


class StopPayload(TypedDict, total=False):
    session_id: str
    agent_id: str
    stop_hook_active: bool
    transcript_path: str
    session_crons: list[ScheduledWakeup]


def _record_queued(session_id: str, transcript: str) -> None:
    """Add the prompts nate typed during the turn to the prompt record (List 923)."""
    try:
        from pathlib import Path

        from scripts.lib import transcripts
        from scripts.production import prompt_record

        source = Path(transcript).resolve() if transcript else None
        if source is None or source.stem != session_id or not transcripts.in_account_projects(source):
            return
        prompt_record.record_queued(source)
    except Exception as error:
        lines = str(error).splitlines()
        detail = lines[0] if lines else ""
        print(f"conversation-pause: prompt record: {type(error).__name__}: {detail}", file=sys.stderr)


def main(*, budgeted: bool = False) -> None:
    payload = cast(StopPayload, json.loads(sys.stdin.read()))
    if "agent_id" in payload:
        return
    session_id = payload.get("session_id", "")
    if not session_id:
        return
    _record_queued(session_id, payload.get("transcript_path", ""))
    wakeups = payload.get("session_crons", [])
    records_scheduled_prompts = "session_crons" in payload and (
        bool(wakeups) or scheduled_prompts_path(session_id).exists()
    )
    marks_reply_ended = (
        not payload.get("stop_hook_active", False)
        and record_path(session_id).exists()
    )
    if not records_scheduled_prompts and not marks_reply_ended:
        return

    def record_stop() -> None:
        from scripts.hooks import pause_record

        if records_scheduled_prompts:
            pause_record.record_scheduled_prompts(
                session_id,
                tuple(pause_record.ScheduledTaskPrompt(
                    wakeup["id"], wakeup["prompt"], wakeup["recurring"]
                ) for wakeup in wakeups),
            )
        if marks_reply_ended:
            pause_record.mark_reply_ended(
                session_id, pause_record.now_epoch()
            )

    if budgeted:
        run_hook_with_budget(record_stop)
    else:
        record_stop()


if __name__ == "__main__":
    try:
        main(budgeted=True)
    except Exception as error:
        print_hook_error(error)
    raise SystemExit(0)
