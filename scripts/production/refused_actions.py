"""Record classifier refusals and file questions for unresolved work."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.agents.remote import local_machine
from scripts.lib import conf, file_lock, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.message import rca, session_send
from scripts.production import record_store, staff, the_list, update_registration

_RECORD_MARKERS = (b'"tool_use"', b'"tool_result"')
_MISSING_TRANSCRIPT_GRACE = 86400


class PendingRefusal(TypedDict):
    at: float
    label: str
    reason: str


class TranscriptPosition(TypedDict):
    source: str
    offset: int
    complete: bool
    calls: dict[str, str]


class UnitRefusals(TypedDict):
    sessions: list[str]
    last_seen: NotRequired[dict[str, float]]
    resumed_through: NotRequired[float]
    positions: dict[str, TranscriptPosition]
    refusals: dict[str, PendingRefusal]
    resumed: dict[str, float]
    first_at: float
    announced: str


@dataclass(frozen=True)
class RefusalScan:
    projects: Path
    folder: Path
    send: Path
    machine: str
    now: float
    deadline: float
    delay: float

    @cached_property
    def list_items(self) -> tuple[the_list.ScannedListRow, ...]:
        return the_list.scan_list_records()

    @cached_property
    def question_owners(self) -> dict[str, tuple[staff.StaffId, ...]]:
        owners: dict[str, set[staff.StaffId]] = {}
        for folder in record_store.owner_state_paths(record_store.state_root(), "questions", strict=True):
            for path in folder.glob("question-*-refusal-*.md"):
                unit = path.name.removeprefix("question-").rsplit("-refusal-", 1)[0]
                owners.setdefault(unit, set()).add(staff.StaffId(folder.parent.name))
        return {unit: tuple(sorted(rows)) for unit, rows in owners.items()}


def _read_state(path: Path) -> UnitRefusals:
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return UnitRefusals(sessions=[], positions={}, refusals={}, resumed={}, first_at=0, announced="")
    if not isinstance(saved, dict):
        raise ValueError("The refusal state needs an object.")
    fields = cast(dict[str, object], saved)
    if "first_at" not in fields:
        return UnitRefusals(sessions=cast(list[str], fields.get("sessions", [])), positions={}, refusals={},
                            resumed={}, first_at=0, announced="")
    return cast(UnitRefusals, cast(object, saved))


def _save_state(path: Path, state: UnitRefusals) -> None:
    write_text_atomic(path, json.dumps(state) + "\n", new_file_mode=0o600)


@contextmanager
def _locked_state(folder: Path, member: staff.StaffId) -> Generator[UnitRefusals]:
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / f"{member}.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            raise BlockingIOError(f"The refusal records for {member} are in use.")
        path = folder / f"{member}.json"
        state = _read_state(path)
        before = json.dumps(state)
        try:
            yield state
        finally:
            if json.dumps(state) != before:
                _save_state(path, state)


def _label(block: transcripts.ContentBlock) -> str:
    fields = block.get("input", {})
    target = fields.get("command") or fields.get("file_path") or fields.get("notebook_path")
    name = block.get("name", "")
    return f"{name} {rca.one_line(target)[:300]}".strip() if isinstance(target, str) else name


def _classifier_reason(entry: transcripts.TranscriptEntry, block: transcripts.ContentBlock) -> str:
    """Read the reason for a classifier refusal from its tool result."""
    if entry.get("toolDenialKind") != "automode-blocked" or block.get("is_error") is not True:
        return ""
    body = block.get("content")
    if not isinstance(body, str) or not body.startswith(rca.CLASSIFIER_REFUSAL):
        return ""
    reason = body.removeprefix(rca.CLASSIFIER_REFUSAL).strip().removeprefix("Reason: ")
    return rca.one_line(reason.partition(" If you")[0]) or "The permission check refused the action."


def _observe(state: UnitRefusals, position: TranscriptPosition, entry: transcripts.TranscriptEntry,
             member: staff.StaffId, session: str) -> None:
    for block in transcripts.blocks_of(entry):
        if entry.get("type") == "assistant" and block.get("type") == "tool_use" and (tool := block.get("id")):
            position["calls"][tool] = _label(block)
        if entry.get("type") != "user" or block.get("type") != "tool_result":
            continue
        tool = block.get("tool_use_id", "")
        label = position["calls"].pop(tool, f"Tool call {tool}")
        reason = _classifier_reason(entry, block)
        if not tool or not reason:
            continue
        identity = f"{member}/{session}/{tool}"
        if identity in state["resumed"]:
            continue
        try:
            stamp = datetime.fromisoformat(entry.get("timestamp", ""))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            continue
        at = stamp.timestamp()
        if at <= state.get("resumed_through", 0):
            continue
        if (pending := state["refusals"].get(identity)) is not None:
            pending["at"] = min(pending["at"], at)
            state["first_at"] = min(state["first_at"] or at, at)
            continue
        state["refusals"][identity] = PendingRefusal(at=at, label=label, reason=reason[:500])
        state["first_at"] = min(state["first_at"] or at, at)


def _decoded_path(path: Path, target: Path, deadline: float) -> Path:
    if target.is_file():
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            transcripts.decompress_transcript(path, output, timeout=max(0.001, deadline - time.monotonic()))
        _ = temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def _read_transcript(path: Path, state: UnitRefusals, member: staff.StaffId, session: str, deadline: float, cache_dir: Path) -> bool:
    stat = path.stat()
    source = f"{path}:{stat.st_dev}:{stat.st_ino}"
    compressed = path.suffix == ".zst"
    if compressed:
        source += f":{stat.st_mtime_ns}"
    position = state["positions"].setdefault(str(transcripts.uncompressed_path(path)),
                                             TranscriptPosition(source="", offset=0, complete=False, calls={}))
    if source != position["source"] or (not compressed and stat.st_size < position["offset"]):
        position.update(source=source, offset=0, complete=False, calls={})
    if (compressed and position["complete"]) or (not compressed and stat.st_size == position["offset"]):
        return True
    position["complete"] = False
    decoded = _decoded_path(path, cache_dir / hashlib.sha256(source.encode()).hexdigest(), deadline) if compressed else path
    with decoded.open("rb") as stream:
        _ = stream.seek(position["offset"])
        while time.monotonic() < deadline:
            line = stream.readline()
            if not line:
                position["complete"] = True
                if compressed:
                    decoded.unlink(missing_ok=True)
                return True
            if not compressed and not line.endswith(b"\n"):
                return False
            position["offset"] = stream.tell()
            if any(marker in line for marker in _RECORD_MARKERS):
                _observe(state, position, transcripts.transcript_entry(line), member, session)
    return False


def _discover(state: UnitRefusals, member: staff.StaffRow, scan: RefusalScan) -> None:
    session = member.current_session
    if session and session not in state["sessions"]:
        state["sessions"].append(session)
    seen = state.setdefault("last_seen", {})
    for session in list(state["sessions"]):
        if time.monotonic() >= scan.deadline:
            return
        sources = (*transcripts.transcript_paths(scan.projects, f"*/{session}.jsonl"),
                   *transcripts.claude_helper_transcripts(scan.projects, session))
        if sources or session == member.current_session:
            if seen.get(session, 0) + 3600 <= scan.now:
                seen[session] = scan.now
        elif seen.setdefault(session, scan.now) + _MISSING_TRANSCRIPT_GRACE <= scan.now:
            state["sessions"].remove(session)
            del seen[session]
            prefix = f"{member.id}/{session}/"
            state["resumed"] = {key: at for key, at in state["resumed"].items() if not key.startswith(prefix)}
        active = {str(transcripts.uncompressed_path(path)) for path in sources}
        for saved in state["positions"].keys() - active:
            logical = Path(saved)
            if logical.stem == session or (logical.parent.name == "subagents" and logical.parent.parent.name == session):
                del state["positions"][saved]
        for path in sources:
            if time.monotonic() >= scan.deadline:
                return
            try:
                _ = _read_transcript(path, state, member.id, session, scan.deadline, scan.folder / "decoded")
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
                print(f"refused-actions: {path}: {error}", file=sys.stderr)


def _prune_decoded(scan: RefusalScan) -> None:
    for path in (scan.folder / "decoded").glob("*"):
        if time.monotonic() >= scan.deadline:
            return
        try:
            if path.stat().st_mtime + _MISSING_TRANSCRIPT_GRACE <= scan.now:
                path.unlink(missing_ok=True)
        except OSError as error:
            print(f"refused-actions: {path}: {error}", file=sys.stderr)


def _showrunner(member: staff.StaffRow, members: staff.StaffSnapshot) -> staff.StaffRow | None:
    row = member
    while row.kind != "showrunner":
        parent = members.parent_of(row)
        if parent is None:
            return None
        row = parent
    return row


def _discard(state: UnitRefusals, identities: frozenset[str]) -> None:
    for key in identities:
        _ = state["refusals"].pop(key, None)
    if not state["refusals"]:
        state["first_at"] = 0
        state["announced"] = ""


def _notify(state: UnitRefusals, scan: RefusalScan, key: str, args: list[str]) -> None:
    if state["announced"] == key:
        return
    budget = min(rca.send_seconds(), scan.deadline - time.monotonic())
    if budget <= 0:
        return
    command = session_send.send_argv(*args, "--key", key, send_script=scan.send)
    result = subprocess.run(command, capture_output=True, check=False, timeout=budget)
    if result.returncode == 0:
        state["announced"] = key
    elif result.stderr:
        print(f"refused-actions: {result.stderr.decode(errors='replace').strip()}", file=sys.stderr)


def _standalone(state: UnitRefusals, member: staff.StaffRow, scan: RefusalScan, now: datetime,
                reasons: dict[str, str], *, ready: bool) -> None:
    items = scan.list_items
    prior = [row for row in items if any(ask.target == member.id and ask.permission_refusals for ask in row.item.asks)]
    closed = frozenset(key for row in prior for ask in row.item.asks
                       if ask.target == member.id and (not ask.is_open or row.item.state is the_list.ItemState.CLOSED)
                       for key in ask.permission_refusals)
    _discard(state, closed)
    reasons = {key: reason for key, reason in reasons.items() if key not in closed}
    if not reasons:
        return
    opened = [row for row in prior if row.item.state is not the_list.ItemState.CLOSED
              and any(ask.target == member.id and ask.is_open and ask.permission_refusals for ask in row.item.asks)]
    owned = [row for row in items if row.item.owner == member.id and row.item.state is not the_list.ItemState.CLOSED]
    working = [row for row in owned if row.item.state is the_list.ItemState.WORKING]
    choices = opened or working or owned
    if not ready and not opened:
        return
    if not opened:
        today = {key.rsplit("/", 1)[0] for row in prior for ask in row.item.asks
                 if ask.target == member.id and ask.opened.astimezone(now.tzinfo).date() == now.date()
                 for key in ask.permission_refusals}
        reasons = {key: reason for key, reason in reasons.items() if key.rsplit("/", 1)[0] not in today}
        if not reasons:
            return
    if len(choices) != 1:
        raise ValueError("The standalone unit does not have one identifiable List item for its Go ask.")
    target, = choices
    saved = the_list.file_refusal_go(target.keeper, target.item.id, member, target.item.producer, reasons,
                                    ready=ready, today=now)
    _discard(state, saved.closed_refusals)
    if isinstance(saved.ask, the_list.Ask) and member.current_session:
        _notify(state, scan, f"permission-refusal:{target.item.id}/{saved.ask.ask_id}",
                ["--to", "user", "--text-id", "session.needs_go", "--refusal-go", "--value", f"session={member.current_session}",
                 "--value", f"item={target.item.number}", "--value", f"ask={saved.ask.ask_id}"])


def _settle(state: UnitRefusals, member: staff.StaffRow, members: staff.StaffSnapshot, scan: RefusalScan,
            *, manual: bool = False) -> None:
    if not state["refusals"]:
        return
    ready = manual or state["first_at"] + scan.delay <= scan.now
    now = datetime.fromtimestamp(scan.now, user_zone())
    reasons = {key: f"- {refusal['label']}. {refusal['reason']}" for key, refusal in state["refusals"].items()}
    prior_owners = scan.question_owners.get(member.id, ())
    current_owner = _showrunner(member, members)
    owner = current_owner
    if owner is None:
        owner = next((row for prior in prior_owners if (row := members.by_id(prior)) is not None), None)
    if owner is None:
        _standalone(state, member, scan, now, reasons, ready=ready)
        return
    saved = update_registration.file_refusal_question(owner, member, now, reasons,
                                                      ready=ready and current_owner is not None, prior_owners=prior_owners)
    state["resumed"].update(dict.fromkeys(saved.closed_refusals & state["refusals"].keys(), scan.now))
    _discard(state, saved.closed_refusals)
    if current_owner is None and isinstance(saved.open_question, update_registration.NoOpenRefusalQuestion):
        remaining = {key: reason for key, reason in reasons.items() if key not in saved.closed_refusals}
        if remaining:
            _standalone(state, member, scan, now, remaining, ready=ready)
        return
    if isinstance(saved.open_question, update_registration.QuestionRecord) and owner.current_session:
        number = saved.open_question.item.get("review_id", "")
        question = saved.open_question
        reopened_by = question.item.get("permission_refusal_reopened_by", "")
        key = f"permission-refusal:{question.owner}/{number}"
        if reopened_by:
            key += "/" + hashlib.sha256(reopened_by.encode()).hexdigest()
        _notify(state, scan, key,
                ["--to", f"session:{owner.current_session}", "--from", "refused-actions", "--once-per-key", "--text",
                 f"For you has question {number} about a permission refusal in {member.name}."])


def _log_member_error(member: staff.StaffRow, error: Exception) -> None:
    print(f"refused-actions: {member.name}: {type(error).__name__}: {error}", file=sys.stderr)


def scan(job: RefusalScan, members: staff.StaffSnapshot) -> None:
    """File known cases before the scan reads more transcripts."""
    job.folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(job.folder / ".scan.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        _scan_members(job, members)


def _scan_members(job: RefusalScan, members: staff.StaffSnapshot) -> None:
    eligible = [member for member in members.rows if member.kind in ("unit", "showrunner", "producer")]
    cursor = job.folder / ".next-member"
    try:
        following = cursor.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        following = ""
    index = next((i for i, row in enumerate(eligible) if row.id == following), 0)
    ordered = eligible[index:] + eligible[:index]
    for member in ordered:
        if time.monotonic() >= job.deadline:
            write_text_atomic(cursor, member.id + "\n")
            return
        if not (job.folder / f"{member.id}.json").is_file():
            continue
        try:
            with _locked_state(job.folder, member.id) as state:
                _settle(state, member, members, job)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError,
                update_registration.RegistrationFailure) as error:
            _log_member_error(member, error)

    _prune_decoded(job)
    for offset, member in enumerate(ordered):
        if staff.member_machine(member) not in ("", job.machine):
            continue
        if time.monotonic() >= job.deadline:
            write_text_atomic(cursor, member.id + "\n")
            return
        try:
            with _locked_state(job.folder, member.id) as state:
                before = set(state["refusals"])
                _discover(state, member, job)
                if set(state["refusals"]) != before and time.monotonic() < job.deadline:
                    _settle(state, member, members, job)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError,
                update_registration.RegistrationFailure) as error:
            _log_member_error(member, error)
        if time.monotonic() >= job.deadline:
            next_member = eligible[(index + offset + 1) % len(eligible)].id
            write_text_atomic(cursor, next_member + "\n")
            return
    cursor.unlink(missing_ok=True)


def _job() -> RefusalScan:
    settings = conf.read_or_repository("stall_watch", missing_keys_from_repository=True)
    seconds = settings.number("refusal_scan_seconds")
    interval = update_registration.REFUSAL_SCAN_INTERVAL_MINUTES * 60
    delay = max(0, settings.whole("refusal_question_minutes") * 60 - interval - seconds)
    projects = Path(os.environ.get("STALL_WATCH_PROJECTS_DIR") or Path.home() / ".claude" / "projects")
    folder = Path(os.environ.get("STALL_WATCH_STATE_DIR") or Path.home() / ".local/state/stall-watch") / "refused-actions"
    send = Path(os.environ.get("STALL_WATCH_SEND") or session_send.SEND_SCRIPT)
    return RefusalScan(projects, folder, send, local_machine(), time.time(), time.monotonic() + seconds, delay)


class RefusalArguments(argparse.Namespace):
    command: str = ""
    identity: str = ""
    all: bool = False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("scan", help="file questions for unresolved refusals")
    _ = commands.add_parser("pending", help="list the current unit's refusal IDs")
    _ = commands.add_parser("file", help="file a question when a refusal stops work")
    resume = commands.add_parser("resumed", help="record that the refused work resumed")
    selection = resume.add_mutually_exclusive_group(required=True)
    _ = selection.add_argument("identity", nargs="?", help="one refusal ID from pending")
    _ = selection.add_argument("--all", action="store_true", help="record all pending refusals as resumed")
    options = parser.parse_args(argv, namespace=RefusalArguments())
    try:
        command = options.command
        job = _job()
        members = staff.snapshot()
        if command == "scan":
            scan(job, members)
            return 0
        member = members.by_current_session(staff.caller_identity())
        if member is None or member.kind not in ("unit", "showrunner", "producer"):
            raise ValueError("Run this command in the staff session that owns the refusal.")
        with _locked_state(job.folder, member.id) as state:
            if command == "resumed" and options.all:
                cutoff = max(job.now, state.get("resumed_through", 0))
                state["resumed_through"] = cutoff
                _discard(state, frozenset(key for key, refusal in state["refusals"].items() if refusal["at"] <= cutoff))
                return 0
            _discover(state, member, job)
            if command == "pending":
                for identity, refusal in state["refusals"].items():
                    print(f"{identity} {refusal['label']}")
            elif command == "file":
                _settle(state, member, members, job, manual=True)
            else:
                targets = frozenset((options.identity,))
                if targets - state["refusals"].keys() - state["resumed"].keys():
                    raise ValueError("Use pending to find a refusal ID for this session.")
                state["resumed"].update(dict.fromkeys(targets, job.now))
                _discard(state, targets)
        return 0
    except (OSError, ValueError, update_registration.RegistrationFailure, subprocess.SubprocessError) as error:
        print(f"refused-actions: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
