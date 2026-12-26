#!/usr/bin/env python3
"""Pause a session's automatic updates when a conversation begins, and record the user's activity."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import sys
from datetime import UTC, datetime
from typing import TypedDict, cast

from scripts.hooks.hook_budget import print_hook_error, run_hook_with_budget


class PromptPayload(TypedDict, total=False):
    session_id: str
    prompt: str
    agent_id: str
    transcript_path: str


def main(*, budgeted: bool = False) -> None:
    started_at = datetime.now(UTC)
    payload = cast(PromptPayload, json.loads(sys.stdin.read()))
    try:
        from scripts.hooks.compaction_marker import clear

        clear(payload.get("session_id", ""))
    except Exception:
        pass
    if "agent_id" in payload:
        return
    session_id = payload.get("session_id", "")
    if not session_id:
        return
    prompt = payload.get("prompt", "")

    def process_prompt() -> None:
        from scripts.hooks import conversation_pause, goal_card, prompt_steps

        source = conversation_pause.prompt_source(
            prompt,
            conversation_pause.scheduled_senders,
            lambda: conversation_pause.read_scheduled_prompts(session_id),
        )
        submitted = prompt_steps.SubmittedPrompt(session_id, prompt, source, payload.get("transcript_path", ""))
        prompt_steps.record_courier_prompt(submitted, started_at)
        prompt_steps.record_arrival(submitted)
        now = conversation_pause.now_epoch()
        if source is conversation_pause.PromptSource.SCHEDULED:
            conversation_pause.consume_scheduled_prompt(session_id, prompt)
        # Read the staff pointer so long waits retain the current run.
        from scripts.lib import unit_runs

        record = conversation_pause.session_staff(session_id)
        run = unit_runs.open_run(session_id, record=record)
        if run is not None:
            from scripts.direct.progress_history import finish_turn_wait

            finish_turn_wait(run, session_id, source=source.name, prompt=prompt)
        prompt_steps.record_user(submitted, record, now)
        goal_context = goal_card.context(record, is_typed=lambda: submitted.typed)
        holds_context = goal_card.holds_context(session_id, record=record)
        reply = conversation_pause.message_arrived(session_id, source, prompt, now, record=record)
        prompt_steps.print_context("\n\n".join(filter(None, (
            goal_context, prompt_steps.reply_context(reply), prompt_steps.mac_context(submitted), holds_context))), reply)

    if budgeted:
        run_hook_with_budget(process_prompt)
    else:
        process_prompt()


if __name__ == "__main__":
    try:
        main(budgeted=True)
    except Exception as error:
        print_hook_error(error)
    raise SystemExit(0)
