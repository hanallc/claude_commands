#!/usr/bin/env python3
"""Submit Nate's approved words to one local session."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import cast

from scripts.agents import remote
from scripts.herdr import pane_reader, herdr
from scripts.herdr.herdr_types import HerdrFailure
from scripts.hooks import conversation_pause
from scripts.lib import operation_deadline, prompt_ledger
from scripts.lib.transcripts import open_transcript, transcript_fields
from scripts.message import roster, sessions
from scripts.production import nate_turns, session_pane, staff, worker_admission


def ask_prefixes(script: str, *arguments: str) -> tuple[tuple[str, ...], ...]:
    """Use the same launcher paths for Delegate and Top priority."""
    return (
        *((f"{root}scripts/lib/py", f"{root}scripts/production/{script}", *arguments)
          for root in ("~/.claude/", "/home/natepiano/.claude/", "/Users/natepiano/.claude/",
                       "/Users/natemccoy/.claude/", "")),
        ("./scripts/lib/py", f"scripts/production/{script}", *arguments),
    )


def ask_rules(prefixes: tuple[tuple[str, ...], ...]) -> tuple[str, ...]:
    return tuple(f"Bash({' '.join(prefix)} *)" for prefix in prefixes)


DELEGATE_PREFIXES = ask_prefixes("delegate.py")
DELEGATE_ASK_RULES = ask_rules(DELEGATE_PREFIXES)
MISSING_RULE = "the live settings lack one or more delegate ask rules. Nate adds them by hand"
UNPROVED_WORDS = "the words must appear exactly in nate's newest typed prompt"
USE_RECORD = Path(".local/state/delegate/uses.jsonl")


class Refused(ValueError):
    """The command cannot confirm delivery."""


@dataclass
class Participant:
    name: str
    session: str = ""
    pane: str = ""


@dataclass
class Use:
    words: str
    producer: Participant
    target: Participant
    time: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    outcome: str = ""


def record_use(descriptor: int, use: Use) -> None:
    line = (json.dumps(asdict(use), ensure_ascii=True) + "\n").encode()
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    try:
        remaining = memoryview(line)
        while remaining:
            remaining = remaining[os.write(descriptor, remaining):]
        os.fsync(descriptor)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)


def require_ask_rule(settings: Path) -> None:
    try:
        fields = cast(object, json.loads(settings.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise Refused(MISSING_RULE) from None
    if isinstance(fields, dict):
        permissions = cast(dict[str, object], fields).get("permissions")
        if isinstance(permissions, dict):
            asks = cast(dict[str, object], permissions).get("ask")
            if isinstance(asks, list) and all(rule in cast(list[object], asks) for rule in DELEGATE_ASK_RULES):
                return
    raise Refused(MISSING_RULE)


def recorded_delivery(session: str, started: datetime) -> bool:
    """Check for a confirmed delivery from the producer after the call began."""
    try:
        stream = (Path.home() / USE_RECORD).open("rb")
    except FileNotFoundError:
        return False
    with stream:
        for raw in herdr.complete_transcript_lines_from_end(stream):
            operation_deadline.check()
            fields = transcript_fields(raw)
            if fields is None:
                raise ValueError("invalid delegate use record")
            match fields:
                case {"outcome": "delivered", "producer": {"session": str(producer)}, "time": str(at)} if producer == session:
                    moment = datetime.fromisoformat(at)
                    if moment.utcoffset() is None:
                        raise ValueError("delegate delivery time has no UTC offset")
                    if moment > started:
                        return True
                case _:
                    continue
    return False


def newest_human_record(session: str) -> tuple[datetime, str | None] | None:
    # Queued entries can reach the ledger out of prompt order.
    newest: tuple[datetime, str | None] | None = None
    session_bytes = session.encode()
    for path in prompt_ledger.month_files(prompt_ledger.directory()):
        with path.open("rb") as stream:
            for raw in herdr.complete_transcript_lines_from_end(stream):
                operation_deadline.check()
                if session_bytes not in raw:
                    continue
                line = prompt_ledger.parse(raw.decode())
                if line is None or line["session_id"] != session or line["source"] not in ("typed", "queued"):
                    continue
                moment = datetime.fromisoformat(line["time"])
                digest = line["prompt_sha256"]
                if newest is None or moment > newest[0]:
                    newest = moment, digest
                elif moment == newest[0] and digest != newest[1]:
                    newest = moment, None
    return newest


def generated_prompt(content: object) -> bool:
    text = nate_turns.prompt_text(content)
    return bool(text and text.strip() and conversation_pause.prompt_source(
        text, frozenset, tuple, lambda _: False) is not conversation_pause.PromptSource.TYPED)


def newest_human_prompt(path: Path) -> nate_turns.TranscriptPrompt:
    queued: nate_turns.TranscriptPrompt | None = None
    with open_transcript(path) as stream:
        for raw in herdr.complete_transcript_lines_from_end(stream):
            operation_deadline.check()
            fields = transcript_fields(raw)
            if fields is None:
                raise Refused(UNPROVED_WORDS)
            if (attachment := nate_turns.human_queue_attachment(fields)) is not None:
                content = attachment.get("prompt")
                prompt = next(nate_turns.queued_turn(fields), None)
            elif nate_turns.human_user_prompt(fields):
                message = fields.get("message")
                content = cast(dict[str, object], message).get("content") if isinstance(message, dict) else None
                prompt = next(nate_turns.typed_turn(fields), None)
            elif fields.get("type") == "queue-operation" and fields.get("operation") == "enqueue":
                # An enqueue lacks the source proof that a human attachment provides.
                content = fields.get("content")
                if generated_prompt(content):
                    continue
                stamp = fields.get("timestamp")
                if queued is not None and isinstance(stamp, str):
                    at = datetime.fromisoformat(stamp)
                    if at.utcoffset() is not None and (
                        at < queued.time or (at == queued.time and content == queued.full_text)
                    ):
                        return queued
                raise Refused(UNPROVED_WORDS)
            else:
                continue
            if generated_prompt(content):
                continue
            if prompt is None:
                raise Refused(UNPROVED_WORDS)
            if isinstance(prompt, nate_turns.QueuedNateWords) or fields.get("promptSource") == "queued":
                # An absorbed prompt can appear after a later enqueue.
                if queued is None or prompt.time > queued.time:
                    queued = prompt
                continue
            return queued if queued is not None and queued.time > prompt.time else prompt
    if queued is not None:
        return queued
    raise Refused(UNPROVED_WORDS)


def require_words(session: str, words: str, projects: Path) -> None:
    """Require the newest human prompt to match the ledger."""
    if not words.strip() or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", words):
        raise Refused("the words must be one nonempty line without control characters")
    path = sessions.latest_transcript(session, projects)
    if path is None:
        raise Refused(UNPROVED_WORDS)
    prompt = newest_human_prompt(path)
    if words in prompt.text and (record := newest_human_record(session)) is not None:
        recorded, digest = record
        window = timedelta(seconds=prompt_ledger.match_seconds())
        if digest == prompt_ledger.digest(prompt.full_text) and abs(prompt.time - recorded) <= window:
            return
    raise Refused(UNPROVED_WORDS)


@dataclass(frozen=True)
class LiveTarget:
    row: staff.StaffRow
    entry: roster.RosterEntry


def target_by_name(name: str, membership: staff.StaffSnapshot, caller: str) -> LiveTarget:
    view = roster.roster(os.environ, roster.ALL_MACHINES, membership=membership)
    live: dict[tuple[str, str, herdr.HerdrPlace | roster.NoHerdrPane], LiveTarget] = {}
    for entry in view.entries:
        if not isinstance(entry.reach, roster.Messageable):
            continue
        native = (entry.session.session_id if isinstance(entry.session, roster.ClaudeSession)
                  else entry.thread.thread_id if isinstance(entry.thread, roster.CodexThread) else "")
        row = membership.by_current_session(native)
        if row is not None and native != caller:
            live[(row.id, entry.machine, entry.pane)] = LiveTarget(row, entry)
    pattern = name.casefold().strip()
    tokens = set(re.split(r"[-\s]+", pattern))
    exact: list[LiveTarget] = []
    partial: list[LiveTarget] = []
    by_words: list[LiveTarget] = []
    for target in live.values():
        label = target.row.name.casefold()
        label_words = set(re.split(r"[-\s]+", label))
        if pattern in (label, membership.qualified_name(target.row).casefold()):
            exact.append(target)
        elif pattern and pattern in label:
            partial.append(target)
        elif pattern and (tokens <= label_words or label_words <= tokens):
            by_words.append(target)
    matches = exact or partial or by_words
    if len(matches) != 1:
        names = ", ".join(sorted(target.row.name for target in live.values())) or "none"
        raise Refused(f"{name!r} matches {len(matches)} live staff rows. Live names: {names}")
    target = matches[0]
    if (staff.worktree_host(target.entry.machine) == staff.worktree_host(remote.local_machine())
            and any(isinstance(problem, roster.PeerNotReachedProblem) for problem in view.problems)):
        raise Refused("the other machine did not answer the live name check")
    return target


def target_place(target: LiveTarget) -> herdr.HerdrPlace:
    native = target.row.current_session
    if target.entry.kind == "claude":
        deadline = time.monotonic() + operation_deadline.remaining()
        registry = sessions.read_registry(for_session=native, deadline=deadline, process_deadline=deadline)
        rows = [item.record for item in registry.entries
                if item.record["sessionId"] == native and sessions.live_session(item.record)]
        if registry.unreadable or len(rows) != 1:
            raise Refused(f"{target.row.name}: the live Claude session is missing or ambiguous")
        return session_pane.record_place(rows[0])
    if isinstance(target.entry.pane, herdr.HerdrPlace):
        return target.entry.pane
    pids = herdr.codex_conversations(wanted=native).live.get(native, ())
    if len(pids) == 1 and isinstance(place := pane_reader.process_placement(pids[0]), herdr.HerdrPlace):
        return place
    raise Refused(f"{target.row.name}: the live Codex pane is missing or ambiguous")


def codex_receipt(home: Path, native: str, text: str, since: datetime) -> bool:
    try:
        path = worker_admission.codex_transcript_source(native, home)
    except ValueError:
        return False
    with open_transcript(path) as stream:
        for raw in herdr.complete_transcript_lines_from_end(stream):
            operation_deadline.check()
            row = transcript_fields(raw)
            if row is None:
                continue
            match row:
                case {"timestamp": str(stamp)} if herdr.queued_prompt(row, native, text):
                    at = datetime.fromisoformat(stamp)
                    if at.utcoffset() is not None and at > since:
                        return True
                case {"timestamp": str(stamp), "type": "event_msg",
                      "payload": {"type": "user_message", "message": str(message)}}:
                    at = datetime.fromisoformat(stamp)
                    if at.utcoffset() is not None and at <= since:
                        return False
                    if at.utcoffset() is not None and message == text:
                        return True
                case _:
                    continue
    return False


def deliver(use: Use, home: Path) -> None:
    if os.environ.get("CODEX_THREAD_ID"):
        raise Refused("Codex callers cannot use delegate")
    membership = staff.snapshot()
    caller = membership.by_current_session(use.producer.session)
    if caller is not None:
        use.producer.name = caller.name
    if caller is None or caller.kind != "producer":
        raise Refused("delegate requires a Claude producer")
    settings = home / ".claude" / "settings.json"
    require_ask_rule(settings)
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or settings.parent)
    if config != settings.parent:
        require_ask_rule(config / settings.name)
    with operation_deadline.within(time.monotonic() + pane_reader.PROGRAM_TIMEOUT_SECONDS):
        require_words(caller.current_session, use.words, config / "projects")
    target = target_by_name(use.target.name, membership, caller.current_session)
    native = target.row.current_session
    use.target = Participant(target.row.name, native)
    local = staff.worktree_host(remote.local_machine())
    owner = target.row.ownership
    hosts = (owner.host, target.entry.machine) if isinstance(owner, staff.RecordedOwnership) else (target.entry.machine,)
    for machine in hosts:
        if staff.worktree_host(machine) != local:
            raise Refused(f"{target.row.name} runs on {machine}; delegate types only on this machine")
    codex = target.entry.kind == "codex"
    deadline = time.monotonic() + pane_reader.PROGRAM_TIMEOUT_SECONDS
    with operation_deadline.within(deadline):
        place = target_place(target)
        use.target.pane = session_pane.where_place(place)
        client = herdr.Herdr(place.session)
        terminal = client.command_terminal(place.pane)
        process = client.native_pane_process(place.pane, target.entry.kind, operation_deadline.remaining())
        if process.current_identity != native:
            raise Refused("the target pane belongs to a different session")
        variable, folder = ("CODEX_HOME", ".codex") if codex else ("CLAUDE_CONFIG_DIR", ".claude")
        target_home = Path(process.environment.get(variable) or Path(process.environment.get("HOME", "")) / folder)
        if not target_home.is_absolute():
            raise Refused("the target session has no proved account folder")
        require_ask_rule(settings)
        if config != settings.parent:
            require_ask_rule(config / settings.name)
        require_words(caller.current_session, use.words, config / "projects")
        since = datetime.now(UTC)
        received: Callable[[], bool]
        if codex:
            received = lambda: codex_receipt(target_home, native, use.words, since)
        else:
            cursor = herdr.TranscriptCursor(herdr.SessionTranscript(target_home, native), since)
            cursor.skip_existing_turns()
            received = lambda: isinstance(cursor.submitted_prompt(use.words, exact=True, accept_queue=True), herdr.PromptSubmitted)
        client.idle_command(place.pane, terminal, use.words, target=native, codex=codex, allow_working=True)
        try:
            while not received():
                time.sleep(operation_deadline.remaining(herdr.PANE_POLL_SECONDS))
        except (OSError, ValueError, TimeoutError) as error:
            raise Refused("the transcript did not confirm delivery after submission") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, exit_on_error=False)
    _ = parser.add_argument("--to", required=True)
    _ = parser.add_argument("--words", required=True)
    args = argparse.Namespace(to="", words="")
    invalid = ""
    try:
        _ = parser.parse_args(argv, namespace=args)
    except argparse.ArgumentError as error:
        invalid = str(error)
    home = Path.home()
    use = Use(cast(str, args.words),
              Participant("", os.environ.get("CLAUDE_CODE_SESSION_ID", "") or os.environ.get("CODEX_THREAD_ID", "")),
              Participant(cast(str, args.to)))
    path = home / USE_RECORD
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            try:
                if invalid:
                    raise Refused(invalid)
                deliver(use, home)
                use.outcome = "delivered"
            except (OSError, ValueError, staff.StaffRefused, HerdrFailure,
                    session_pane.NoSuchTarget, subprocess.SubprocessError) as error:
                use.outcome = f"refused: {' '.join(str(error).splitlines())}"
            record_use(descriptor, use)
        finally:
            os.close(descriptor)
    except OSError as error:
        outcome = f"delivered to {use.target.name}. " if use.outcome == "delivered" else ""
        print(f"{outcome}delegate could not save the use record: {error}", file=sys.stderr)
        return 1
    if use.outcome == "delivered":
        print(f"delivered to {use.target.name}")
        return 0
    print(use.outcome, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
