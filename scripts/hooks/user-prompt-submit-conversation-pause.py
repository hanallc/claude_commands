#!/usr/bin/env python3
"""Pause a session's automatic updates when a conversation begins, and record the user's activity."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from scripts.hooks.hook_budget import print_hook_error, run_hook_with_budget

if TYPE_CHECKING:
    from scripts.hooks import conversation_pause
    from scripts.production import staff


class PromptPayload(TypedDict, total=False):
    session_id: str
    prompt: str
    agent_id: str
    transcript_path: str


TYPED_ACTIVITY = "UserTypedPrompt"


def activity_name(source: conversation_pause.PromptSource, prompt: str) -> str:
    """Name the prompt source the way auto_silence.py active takes it."""
    from scripts.hooks import conversation_pause

    if not prompt.strip():
        return "UnknownPrompt"
    return {conversation_pause.PromptSource.TYPED: TYPED_ACTIVITY,
            conversation_pause.PromptSource.PEER: "PeerPrompt",
            conversation_pause.PromptSource.SCHEDULED: "ScriptPrompt",
            conversation_pause.PromptSource.NOTICE: "HarnessNotice"}[source]


def _record_typed_prompt() -> None:
    try:
        from scripts.message import escalate

        escalate.typed()
    except Exception as error:
        lines = str(error).splitlines()
        detail = lines[0] if lines else ""
        print(
            f"conversation-pause: typed stamp: {type(error).__name__}: {detail}",
            file=sys.stderr,
        )


def _record_in_ledger(session_id: str, prompt: str, transcript: str) -> None:
    """Append the typed prompt to the chained prompt record, then start the daily check and the one import.

    Only a prompt to the session transcript in an account folder is recorded, so a hook call
    from a test fixture never writes the live record.
    """
    try:
        from datetime import UTC, datetime

        from scripts.lib import prompt_ledger, transcripts

        source = Path(transcript).resolve() if transcript else None
        if source is None or source.stem != session_id or not transcripts.in_account_projects(source):
            return
        prompt_ledger.append(session_id, prompt, datetime.now(UTC))
        prompt_ledger.start_daily_check()
        from scripts.production import prompt_record

        prompt_record.start_import_if_new()
    except Exception as error:
        lines = str(error).splitlines()
        detail = lines[0] if lines else ""
        print(f"conversation-pause: prompt record: {type(error).__name__}: {detail}", file=sys.stderr)


def _spawn_detached(command: list[str]) -> None:
    """Start a command in its own session that outlives the hook.

    No process object holds it, so a normal hook exit gives no ResourceWarning for a child still running.
    """
    devnull = os.open(os.devnull, os.O_RDWR)
    try:
        _ = os.posix_spawnp(command[0], command, os.environ,
                            file_actions=[(os.POSIX_SPAWN_DUP2, devnull, stream) for stream in (0, 1, 2)], setsid=True)
    finally:
        os.close(devnull)


def _record_activity(session_id: str, source: str, prompt: str, record: staff.StaffSnapshot) -> None:
    """Send the session activity without blocking the prompt hook.

    The user's typed prompt counts in every session; other sources only in a showrunner or unit director.
    """
    try:
        from scripts.hooks import conversation_pause

        if (source != TYPED_ACTIVITY
                and not conversation_pause.is_showrunner_or_unit_director(session_id, record=record)):
            return
        override = os.environ.get("AUTO_SILENCE_COMMAND")
        script = Path(__file__).resolve().parent.parent / "notify" / "auto_silence.py"
        command = [override] if override else [sys.executable, str(script)]
        digest = hashlib.sha256(prompt.encode()).hexdigest()
        _spawn_detached([*command, "active", "--source", source, "--session-id", session_id,
                         "--pane-id", os.environ.get("HERDR_PANE_ID", ""), "--prompt-hash", digest])
    except Exception as error:
        lines = str(error).splitlines()
        detail = lines[0] if lines else ""
        print(f"conversation-pause: auto silence: {type(error).__name__}: {detail}", file=sys.stderr)


def _idle_update_context(session_id: str, typed: bool, now: int, record: staff.StaffSnapshot) -> str:
    """Record nate's typed time, or return the idle update context for any other prompt."""
    try:
        from scripts.hooks import conversation_pause, idle_update

        if not idle_update.has_role(record):
            return ""
        if typed:
            idle_update.typed(session_id, now)
            idle_update.sweep(now, idle_update.limits())
            return ""
        if conversation_pause.director_turn(session_id, record=record) is conversation_pause.DirectorTurn.HOLD:
            return ""
        return idle_update.context(session_id, now, idle_update.limits())
    except Exception as error:
        lines = str(error).splitlines()
        detail = lines[0] if lines else ""
        print(f"conversation-pause: idle update: {type(error).__name__}: {detail}", file=sys.stderr)
        return ""


def main(*, budgeted: bool = False) -> None:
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
        from scripts.hooks import conversation_pause, goal_card

        source = conversation_pause.prompt_source(
            prompt,
            conversation_pause.scheduled_senders,
            lambda: conversation_pause.read_scheduled_prompts(session_id),
        )
        typed = source is conversation_pause.PromptSource.TYPED
        if typed:
            _record_in_ledger(session_id, prompt, payload.get("transcript_path", ""))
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
        from scripts.message import review_hold
        from scripts.production import staff

        try:
            _ = review_hold.sweep_legacy_reviews(staff.local_snapshot)
        except (OSError, ValueError, staff.StaffRefused) as error:
            print(f"saved review messages: {error}", file=sys.stderr)
        if typed:
            _record_typed_prompt()
            from scripts.hooks import review_hold_delivery

            try:
                review_hold_delivery.migrate_legacy_review(record, session_id)
                key = review_hold_delivery.key_in(record, session_id)
                if isinstance(key, review_hold.BatchRecipientKey):
                    review_hold.record_user_prompt(key, now)
            except (OSError, ValueError, KeyError, TypeError) as error:
                print(f"producer batch: {error}", file=sys.stderr)

        activity_source = activity_name(source, prompt)
        _record_activity(session_id, activity_source, prompt, record)
        goal_context = goal_card.context(record, is_typed=lambda: typed)
        idle_context = _idle_update_context(session_id, typed, now, record)
        reply = conversation_pause.message_arrived(session_id, source, prompt, now, record=record)
        mac_context = ""
        if typed and "/Users/" in prompt:
            try:
                from scripts.hooks import mac_files

                mac_context = mac_files.context(prompt)
            except (OSError, ValueError, KeyError):
                pass
        pause_context = "" if reply is conversation_pause.NoReply.NOTHING else reply.context
        context = "\n\n".join(filter(None, (goal_context, pause_context, mac_context, idle_context)))
        if context:
            result: dict[str, object] = {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": context,
                },
            }
            if isinstance(reply, conversation_pause.ShownToUser):
                result["systemMessage"] = reply.system_message
            print(json.dumps(result), flush=True)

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
