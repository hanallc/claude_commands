"""Record classifier refusals and file questions for unresolved work."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import BinaryIO, NotRequired, TypedDict, cast

from scripts.agents.remote import local_machine
from scripts.lib import conf, file_lock, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.message import rca, session_send
from scripts.production import staff, update_registration

_RECORD_MARKERS = (b'"tool_use"', b'"tool_result"')
_MISSING_TRANSCRIPT_GRACE = 86400
_NOTIFIER_TICK_DELAY = 16
_DECODE_STALL_SECONDS = 120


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
    resumed_through: float
    next_source: NotRequired[str]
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

def _read_state(path: Path, now: float) -> tuple[UnitRefusals, bool]:
    """Load the refusal state and report whether the watch start needs a save."""
    try:
        saved = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        saved = {}
    if not isinstance(saved, dict):
        raise ValueError("The refusal state needs an object.")
    fields = cast(dict[str, object], saved)
    starts_watch = "resumed_through" not in fields
    if "first_at" not in fields:
        cutoff = cast(float, fields.get("resumed_through", now))
        return (UnitRefusals(sessions=cast(list[str], fields.get("sessions", [])), positions={}, refusals={},
                             resumed={}, resumed_through=cutoff, first_at=0, announced=""), starts_watch)
    state = cast(UnitRefusals, cast(object, fields))
    if starts_watch:
        _set_refusal_cutoff(state, now)
        state["first_at"] = min((refusal["at"] for refusal in state["refusals"].values()), default=0)
    return state, starts_watch


def _save_state(path: Path, state: UnitRefusals) -> None:
    write_text_atomic(path, json.dumps(state) + "\n", new_file_mode=0o600)


@contextmanager
def _locked_state(folder: Path, member: staff.StaffId, now: float) -> Generator[UnitRefusals]:
    folder.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(folder / f"{member}.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            raise BlockingIOError(f"The refusal records for {member} are in use.")
        path = folder / f"{member}.json"
        state, starts_watch = _read_state(path, now)
        before = json.dumps(state)
        try:
            yield state
        finally:
            if starts_watch or json.dumps(state) != before:
                _save_state(path, state)
            for marker in staff.refusal_handoff_paths(member):
                if marker.name in state["sessions"]:
                    marker.unlink(missing_ok=True)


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
        if at <= state["resumed_through"]:
            continue
        if (pending := state["refusals"].get(identity)) is not None:
            pending["at"] = min(pending["at"], at)
            state["first_at"] = min(state["first_at"] or at, at)
            continue
        state["refusals"][identity] = PendingRefusal(at=at, label=label, reason=reason[:500])
        state["first_at"] = min(state["first_at"] or at, at)


def _source_key(path: Path, stat: os.stat_result) -> str:
    key = f"{path}:{stat.st_dev}:{stat.st_ino}"
    return f"{key}:{stat.st_mtime_ns}" if path.suffix == ".zst" else key


def _archive_cache(folder: Path, source: str) -> Path:
    return folder / hashlib.sha256(source.encode()).hexdigest()


def _decode_archive(path: Path, source: str, folder: Path) -> None:
    """Publish decoded bytes while a separate service reads the archive."""
    target = _archive_cache(folder, source)
    failed = target.with_suffix(".failed")
    if target.is_file() or failed.is_file() or _source_key(path, path.stat()) != source:
        return
    folder.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".partial")
    try:
        with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as output:
            transcripts.decompress_transcript_with_progress(path, output, _DECODE_STALL_SECONDS)
        if _source_key(path, path.stat()) == source:
            _ = partial.replace(target)
        else:
            partial.unlink(missing_ok=True)
    except (OSError, subprocess.CalledProcessError) as error:
        write_text_atomic(failed, f"{error}\n", new_file_mode=0o600)
        print(f"refused-actions: {path}: {error}", file=sys.stderr)


def _queue_decode(path: Path, source: str, folder: Path, deadline: float) -> None:
    budget = deadline - time.monotonic()
    if budget <= 0:
        return
    launcher = Path(__file__).resolve().parents[1] / "lib/py"
    # The service keeps the decoder open across scans. systemd allows one decoder at a time.
    result = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "--no-block",
                             "--unit=refused-actions-decode", "--setenv=PATH=" + os.environ.get("PATH", os.defpath),
                             str(launcher), "-m", "scripts.production.refused_actions", "decode", str(path), source, str(folder)],
                            capture_output=True, check=False, timeout=min(budget, 1), env={**os.environ, "LC_ALL": "C"})
    if result.returncode:
        reason = result.stderr.decode(errors="replace").strip()
        if "Unit refused-actions-decode.service was already loaded" not in reason:
            raise OSError(f"Cannot launch the archive decoder (exit {result.returncode}). {reason}")


class ArchiveReadState(Enum):
    COMPLETE = "complete archive"
    DECODING = "archive decode in progress"
    WAITING = "archive decode has yet to start"


@contextmanager
def _open_archive(path: Path, source: str, folder: Path, deadline: float
                  ) -> Generator[tuple[BinaryIO, ArchiveReadState] | ArchiveReadState]:
    target = _archive_cache(folder, source)
    failed = target.with_suffix(".failed").exists()
    if not target.is_file() and not failed:
        _queue_decode(path, source, folder, deadline)
    for candidate, progress in ((target, ArchiveReadState.COMPLETE),
                                (target.with_suffix(".partial"), ArchiveReadState.DECODING)):
        try:
            stream = candidate.open("rb")
        except FileNotFoundError:
            continue
        with stream:
            yield stream, progress
        return
    if failed:
        raise ValueError("Archive decompression failed.")
    yield ArchiveReadState.WAITING


def _read_transcript(path: Path, state: UnitRefusals, member: staff.StaffId, session: str, deadline: float, cache_dir: Path) -> bool:
    stat = path.stat()
    source = _source_key(path, stat)
    compressed = path.suffix == ".zst"
    position = state["positions"].setdefault(str(transcripts.uncompressed_path(path)),
                                             TranscriptPosition(source="", offset=0, complete=False, calls={}))
    if source != position["source"] or (not compressed and stat.st_size < position["offset"]):
        position.update(source=source, offset=0, complete=False, calls={})
    if (compressed and position["complete"]) or (not compressed and stat.st_size == position["offset"]):
        return True
    position["complete"] = False
    if compressed:
        with _open_archive(path, source, cache_dir, deadline) as archive:
            if isinstance(archive, ArchiveReadState):
                return False
            stream, progress = archive
            complete = _read_lines(stream, state, position, member, session, deadline,
                                   archive_complete=progress is ArchiveReadState.COMPLETE)
        if complete and progress is ArchiveReadState.COMPLETE:
            position["complete"] = True
            _archive_cache(cache_dir, source).unlink(missing_ok=True)
        return position["complete"]
    with path.open("rb") as stream:
        return _read_lines(stream, state, position, member, session, deadline)


def _read_lines(stream: BinaryIO, state: UnitRefusals, position: TranscriptPosition,
                member: staff.StaffId, session: str, deadline: float, *, archive_complete: bool = False) -> bool:
    _ = stream.seek(position["offset"])
    while time.monotonic() < deadline:
        line = stream.readline()
        if not line:
            return True
        if not archive_complete and not line.endswith(b"\n"):
            return False
        position["offset"] = stream.tell()
        if any(marker in line for marker in _RECORD_MARKERS):
            _observe(state, position, transcripts.transcript_entry(line), member, session)
    return False


class Discovery(Enum):
    COMPLETE = "transcripts read"
    INCOMPLETE = "transcripts left to read"


def _discover(state: UnitRefusals, member: staff.StaffRow, scan: RefusalScan) -> Discovery:
    sessions = (member.current_session, *(path.name for path in staff.refusal_handoff_paths(member.id)))
    state["sessions"].extend(session for session in sessions if session and session not in state["sessions"])
    seen = state.setdefault("last_seen", {})
    discovered: list[tuple[str, Path]] = []
    for session in list(state["sessions"]):
        if time.monotonic() >= scan.deadline:
            return Discovery.INCOMPLETE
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
        discovered.extend((session, path) for path in sources)
    next_source = state.pop("next_source", "")
    start = next((index for index, (_, path) in enumerate(discovered)
                  if str(transcripts.uncompressed_path(path)) == next_source), 0)
    ordered = discovered[start:] + discovered[:start]
    outcome = Discovery.COMPLETE
    for index, (session, path) in enumerate(ordered):
        if time.monotonic() >= scan.deadline:
            state["next_source"] = str(transcripts.uncompressed_path(path))
            return Discovery.INCOMPLETE
        try:
            if not _read_transcript(path, state, member.id, session, scan.deadline, scan.folder / "decoded"):
                outcome = Discovery.INCOMPLETE
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
            print(f"refused-actions: {path}: {error}", file=sys.stderr)
            outcome = Discovery.INCOMPLETE
        if time.monotonic() >= scan.deadline:
            next_path = ordered[(index + 1) % len(ordered)][1]
            state["next_source"] = str(transcripts.uncompressed_path(next_path))
            return Discovery.INCOMPLETE
    return outcome


def _prune_decoded(scan: RefusalScan) -> None:
    for path in (scan.folder / "decoded").glob("*"):
        if time.monotonic() >= scan.deadline:
            return
        try:
            if path.stat().st_mtime + _MISSING_TRANSCRIPT_GRACE <= scan.now:
                path.unlink(missing_ok=True)
        except OSError as error:
            print(f"refused-actions: {path}: {error}", file=sys.stderr)


def _discard(state: UnitRefusals, identities: frozenset[str]) -> None:
    for key in identities:
        _ = state["refusals"].pop(key, None)
    if not state["refusals"]:
        state["first_at"] = 0
        state["announced"] = ""


def _set_refusal_cutoff(state: UnitRefusals, cutoff: float) -> None:
    state["resumed_through"] = cutoff
    _discard(state, frozenset(key for key, refusal in state["refusals"].items() if refusal["at"] <= cutoff))


@dataclass(frozen=True)
class OwnerNotice:
    member: staff.StaffRow
    session: str
    question: str
    key: str


def _send_notices(job: RefusalScan, notices: dict[staff.StaffId, OwnerNotice]) -> None:
    if not notices:
        return
    deadline = time.monotonic() + rca.send_seconds()
    for notice in notices.values():
        member = notice.member
        try:
            with file_lock.exclusive(job.folder / f"{member.id}.notice.lock", wait=False) as lock:
                if lock is file_lock.LockResult.BUSY:
                    continue
                with _locked_state(job.folder, member.id, job.now) as state:
                    if not state["refusals"] or state["announced"] == notice.key:
                        continue
                budget = deadline - time.monotonic()
                if budget <= 0:
                    return
                command = session_send.send_argv(
                    "--to", f"session:{notice.session}", "--from", "refused-actions", "--once-per-key",
                    "--text", f"For you has question {notice.question} about a permission refusal in {member.name}.",
                    "--key", notice.key, send_script=job.send)
                result = subprocess.run(command, capture_output=True, check=False, timeout=budget)
                if result.returncode:
                    reason = (result.stderr or b"").decode(errors="replace").strip()
                    raise OSError(f"The owner notice failed (exit {result.returncode}). {reason}")
                with _locked_state(job.folder, member.id, job.now) as state:
                    if state["refusals"]:
                        state["announced"] = notice.key
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _log_member_error(member, error)


def _settle(state: UnitRefusals, member: staff.StaffRow, scan: RefusalScan,
            notices: dict[staff.StaffId, OwnerNotice],
            *, manual: bool = False) -> bool:
    if not state["refusals"]:
        return False
    ready = manual or state["first_at"] + scan.delay <= scan.now
    now = datetime.fromtimestamp(scan.now, user_zone())
    reasons = {key: f"- {refusal['label']}. {refusal['reason']}" for key, refusal in state["refusals"].items()}
    saved = update_registration.file_refusal_question(update_registration.RefusalOwnerFromStaff.CURRENT,
                                                      member, now, reasons, ready=ready)
    state["resumed"].update(dict.fromkeys(saved.closed_refusals & state["refusals"].keys(), scan.now))
    _discard(state, saved.closed_refusals)
    question = saved.open_question
    if isinstance(question, update_registration.NoOpenRefusalQuestion):
        return False
    owner = staff.snapshot().by_id(question.owner)
    if owner is not None and owner.current_session:
        number = question.item.get("review_id", "")
        reopened_by = question.item.get("permission_refusal_reopened_by", "")
        key = f"permission-refusal:{question.owner}/{number}"
        if reopened_by:
            key += "/" + hashlib.sha256(reopened_by.encode()).hexdigest()
        if state["announced"] != key:
            notices[member.id] = OwnerNotice(member, owner.current_session, number, key)
    return True


def _log_member_error(member: staff.StaffRow, error: Exception) -> None:
    print(f"refused-actions: {member.name}: {type(error).__name__}: {error}", file=sys.stderr)


def scan(job: RefusalScan, members: staff.StaffSnapshot) -> None:
    """File known cases before the scan reads more transcripts."""
    if job.machine != staff.OWNER_MACHINE:
        return
    job.folder.mkdir(parents=True, exist_ok=True)
    notices: dict[staff.StaffId, OwnerNotice] = {}
    with file_lock.exclusive(job.folder / ".scan.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        _scan_members(job, members, notices)
    _send_notices(job, notices)


def _scan_members(job: RefusalScan, members: staff.StaffSnapshot, notices: dict[staff.StaffId, OwnerNotice]) -> None:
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
            with _locked_state(job.folder, member.id, job.now) as state:
                _ = _settle(state, member, job, notices)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError,
                staff.StaffRefused, update_registration.RegistrationFailure) as error:
            _log_member_error(member, error)

    _prune_decoded(job)
    for offset, member in enumerate(ordered):
        if staff.member_machine(member) not in ("", job.machine):
            continue
        if time.monotonic() >= job.deadline:
            write_text_atomic(cursor, member.id + "\n")
            return
        try:
            with _locked_state(job.folder, member.id, job.now) as state:
                before = set(state["refusals"])
                _ = _discover(state, member, job)
                if set(state["refusals"]) != before and time.monotonic() < job.deadline:
                    _ = _settle(state, member, job, notices)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError,
                staff.StaffRefused, update_registration.RegistrationFailure) as error:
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
    delay = max(0, settings.whole("refusal_question_minutes") * 60 - 2 * interval - _NOTIFIER_TICK_DELAY - seconds)
    projects = Path(os.environ.get("STALL_WATCH_PROJECTS_DIR") or Path.home() / ".claude" / "projects")
    folder = Path(os.environ.get("STALL_WATCH_STATE_DIR") or Path.home() / ".local/state/stall-watch") / "refused-actions"
    send = Path(os.environ.get("STALL_WATCH_SEND") or session_send.SEND_SCRIPT)
    return RefusalScan(projects, folder, send, local_machine(), time.time(), time.monotonic() + seconds, delay)


class RefusalArguments(argparse.Namespace):
    command: str = ""
    identity: str = ""
    all: bool = False
    archive: Path = Path()
    source: str = ""
    cache: Path = Path()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("scan", help="file questions for unresolved refusals")
    _ = commands.add_parser("pending", help="list the current unit's refusal IDs")
    _ = commands.add_parser("file", help="file a question when a refusal stops work")
    decode = commands.add_parser("decode", help="decode an archive for the refusal scan service")
    _ = decode.add_argument("archive", type=Path)
    _ = decode.add_argument("source")
    _ = decode.add_argument("cache", type=Path)
    resume = commands.add_parser("resumed", help="record that the refused work resumed")
    selection = resume.add_mutually_exclusive_group(required=True)
    _ = selection.add_argument("identity", nargs="?", help="one refusal ID from pending")
    _ = selection.add_argument("--all", action="store_true", help="record all pending refusals as resumed")
    options = parser.parse_args(argv, namespace=RefusalArguments())
    try:
        command = options.command
        if local_machine() != staff.OWNER_MACHINE:
            raise ValueError(f"Refusal questions are available on {staff.OWNER_MACHINE}.")
        if command == "decode":
            _decode_archive(options.archive, options.source, options.cache)
            return 0
        job = _job()
        members = staff.snapshot()
        if command == "scan":
            scan(job, members)
            return 0
        member = members.by_current_session(staff.caller_identity())
        if member is None or member.kind not in ("unit", "showrunner", "producer"):
            raise ValueError("Run this command in the staff session that owns the refusal.")
        notices: dict[staff.StaffId, OwnerNotice] = {}
        with _locked_state(job.folder, member.id, job.now) as state:
            if command == "resumed" and options.all:
                _set_refusal_cutoff(state, max(job.now, state["resumed_through"]))
                return 0
            discovery = _discover(state, member, job)
            if command == "pending":
                for identity, refusal in state["refusals"].items():
                    print(f"{identity} {refusal['label']}")
            elif command == "file":
                filed = _settle(state, member, job, notices, manual=True)
                if not filed and discovery is Discovery.INCOMPLETE:
                    raise ValueError("The scan is incomplete. Retry file after the scan reads more transcripts.")
            else:
                targets = frozenset((options.identity,))
                if targets - state["refusals"].keys() - state["resumed"].keys():
                    raise ValueError("Use pending to find a refusal ID for this session.")
                state["resumed"].update(dict.fromkeys(targets, job.now))
                _discard(state, targets)
        _send_notices(job, notices)
        return 0
    except (OSError, ValueError, staff.StaffRefused, update_registration.RegistrationFailure, subprocess.SubprocessError) as error:
        print(f"refused-actions: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
