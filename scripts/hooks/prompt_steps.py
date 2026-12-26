"""The record steps of a submitted prompt.

The Claude and the Codex prompt hook share these steps. Only the Claude hook calls `record_courier_prompt`.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from scripts.hooks import conversation_pause
    from scripts.lib import prompt_ledger
    from scripts.production import staff


@dataclass(frozen=True)
class SubmittedPrompt:
    """One prompt of a main session. The transcript is the path in the hook input."""

    session: str
    text: str
    source: conversation_pause.PromptSource
    transcript: str

    @property
    def typed(self) -> bool:
        from scripts.hooks import conversation_pause

        return self.source is conversation_pause.PromptSource.TYPED


TYPED_ACTIVITY = "UserTypedPrompt"
# The later steps of the hook need the rest of its five seconds.
COURIER_PROMPT_SECONDS = 2


def activity_name(source: conversation_pause.PromptSource, prompt: str) -> str:
    """Name the prompt source the way auto_silence.py active takes it."""
    from scripts.hooks import conversation_pause

    if not prompt.strip():
        return "UnknownPrompt"
    return {conversation_pause.PromptSource.TYPED: TYPED_ACTIVITY,
            conversation_pause.PromptSource.PEER: "PeerPrompt",
            conversation_pause.PromptSource.SCHEDULED: "ScriptPrompt",
            conversation_pause.PromptSource.NOTICE: "HarnessNotice"}[source]


def record_courier_prompt(prompt: SubmittedPrompt, at: datetime) -> None:
    """Tell cargo-courier the UTC time of a typed prompt, and wait: the hook releases messages later.

    An absent, damaged or refused cargo-courier changes nothing in the hook, so no result is read or printed.
    """
    if not prompt.typed:
        return
    try:
        from scripts.lib import conf
        from scripts.production import courier_index

        with conf.diagnostics(report=False):
            program = courier_index.find_courier()
        from scripts.lib import time_limit

        _ = time_limit.run(time.monotonic() + COURIER_PROMPT_SECONDS, 0, [
            program, "prompt", "record", "--native", f"session:{prompt.session}",
            "--at", at.isoformat().replace("+00:00", "Z")], output=time_limit.CommandOutput.DISCARD)
    except Exception:
        pass


def record_typed_prompt() -> None:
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


def record_in_ledger(session_id: str, prompt: str, transcript: str, source: prompt_ledger.HookSource = "typed") -> None:
    """Append the prompt to the chained prompt record, then start the daily check and the one import.

    Only a prompt to the session transcript in an account folder of Claude or Codex is recorded,
    so a hook call from a test fixture never writes the live record.
    """
    try:
        from datetime import UTC, datetime

        from scripts.lib import prompt_ledger, transcripts

        path = Path(transcript).resolve() if transcript else None
        if path is None or not (path.stem == session_id and transcripts.in_account_projects(path)
                                or transcripts.in_codex_account_sessions(path, session_id)):
            return
        prompt_ledger.append(session_id, prompt, datetime.now(UTC), source=source)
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


def record_activity(session_id: str, source: str, prompt: str, record: staff.StaffSnapshot) -> None:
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


def _script_words(prompt: SubmittedPrompt) -> bool:
    """Whether a script gave words that the conversation file shows as words of nate."""
    from scripts.hooks import conversation_pause

    if prompt.source is not conversation_pause.PromptSource.SCHEDULED:
        return False
    from scripts.production import nate_turns

    return bool(nate_turns.typed_words(prompt.text))


def record_arrival(prompt: SubmittedPrompt) -> None:
    """Record the receipt of a move's resume message and who typed the words, before a step that can fail."""
    if "Shown sender: shutdown" in prompt.text:
        from scripts.accounts import moves

        try:
            moves.record_resume_delivery(prompt.session, prompt.text)
        except OSError as error:
            print(f"Could not save resume delivery: {error}", file=sys.stderr)
    if prompt.typed:
        record_in_ledger(prompt.session, prompt.text, prompt.transcript)
    elif _script_words(prompt):
        record_in_ledger(prompt.session, prompt.text, prompt.transcript, "script")


def record_user(prompt: SubmittedPrompt, record: staff.StaffSnapshot, now: int) -> None:
    """Record that the user typed, release a saved review, and send the session activity."""
    if prompt.typed:
        from scripts.hooks import review_hold_delivery
        from scripts.message import review_hold

        record_typed_prompt()
        try:
            review_hold_delivery.release_saved_review(record, prompt.session)
            key = review_hold_delivery.key_in(record, prompt.session)
            if isinstance(key, review_hold.BatchRecipientKey):
                review_hold.record_user_prompt(key, now)
        except review_hold.BATCH_READ_ERRORS as error:
            print(f"producer batch: {error}", file=sys.stderr)
    record_activity(prompt.session, activity_name(prompt.source, prompt.text), prompt.text, record)


def mac_context(prompt: SubmittedPrompt) -> str:
    """Give the copy commands for the Mac files that a typed prompt names."""
    if not prompt.typed or "/Users/" not in prompt.text:
        return ""
    try:
        from scripts.hooks import mac_files

        return mac_files.context(prompt.text)
    except (OSError, ValueError, KeyError):
        return ""


def reply_context(reply: conversation_pause.HookReply) -> str:
    from scripts.hooks import conversation_pause

    return "" if reply is conversation_pause.NoReply.NOTHING else reply.context


def print_context(context: str, reply: conversation_pause.HookReply) -> None:
    """Print the hook result when a step gave context."""
    if not context:
        return
    from scripts.hooks import conversation_pause

    result: dict[str, object] = {"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit", "additionalContext": context,
    }}
    if isinstance(reply, conversation_pause.ShownToUser):
        result["systemMessage"] = reply.system_message
    print(json.dumps(result), flush=True)
