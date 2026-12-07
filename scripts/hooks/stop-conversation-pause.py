#!/usr/bin/env python3
"""Record when a session reply finishes during an update pause, and the prompts nate queued in the turn."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import subprocess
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


PROMPT_RECORD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "production", "prompt_record.py")


def _record_queued(session_id: str, transcript: str) -> None:
    """Start the read of the prompts nate typed during the turn in its own process (List 923).

    The Stop worker imports no production module, so the record write runs outside it.
    """
    if not transcript:
        return
    try:
        _ = subprocess.Popen([sys.executable, PROMPT_RECORD, "queued", session_id, transcript],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except OSError as error:
        print(f"conversation-pause: prompt record: {type(error).__name__}: {error.strerror}", file=sys.stderr)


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
