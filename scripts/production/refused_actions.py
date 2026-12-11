"""Send permission refusal notices and handle the unit's response."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import BinaryIO, NotRequired, TypedDict, cast

from scripts.agents.remote import local_machine
from scripts.lib import conf, file_lock, transcripts
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.user_zone import user_zone
from scripts.message import rca, session_send
from scripts.production import record_store, staff, update_registration

_RECORD_MARKERS = (b'"tool_use"', b'"tool_result"')
_MISSING_TRANSCRIPT_GRACE = 86400
_COMMAND = "~/.claude/scripts/lib/py -m scripts.production.refused_actions"
_DECODE_STALL_SECONDS = 120


class PendingRefusal(TypedDict):
    at: float
    label: str
    reason: str
    notified: NotRequired[list[staff.StaffId]]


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


@dataclass(frozen=True)
class RefusalScan:
    projects: Path
    folder: Path
    send: Path
    machine: str
    now: float
    deadline: float
    repair_seconds: float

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
    _ = fields.setdefault("sessions", [])
    _ = fields.setdefault("positions", {})
    _ = fields.setdefault("refusals", {})
    _ = fields.setdefault("resumed", {})
    state = cast(UnitRefusals, cast(object, fields))
    if starts_watch:
        _set_refusal_cutoff(state, now)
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
    if isinstance(command := fields.get("command"), str):
        return command
    target = fields.get("file_path") or fields.get("notebook_path")
    name = block.get("name", "")
    return f"{name} {target}".strip() if isinstance(target, str) else name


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
            continue
        state["refusals"][identity] = PendingRefusal(at=at, label=label, reason=reason)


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


def _set_refusal_cutoff(state: UnitRefusals, cutoff: float) -> None:
    state["resumed_through"] = cutoff
    _discard(state, frozenset(key for key, refusal in state["refusals"].items() if refusal["at"] <= cutoff))


@dataclass(frozen=True)
class RefusalNotice:
    member: staff.StaffRow
    identity: str
    refusal: PendingRefusal
    recipient: staff.StaffId


def _collect_notices(state: UnitRefusals, member: staff.StaffRow, members: staff.StaffSnapshot,
                     notices: list[RefusalNotice]) -> None:
    if not state["refusals"]:
        return
    recipients = [member.id]
    try:
        owner = update_registration.refusal_review_owner(member, members)
    except (OSError, ValueError) as error:
        _log_member_error(member, error)
    else:
        if owner.id != member.id:
            recipients.append(owner.id)
    for identity, refusal in state["refusals"].items():
        notified = refusal.get("notified", [])
        for recipient in recipients:
            if recipient == member.id:
                already_sent = member.id in notified
            else:
                already_sent = any(previous != member.id for previous in notified)
            if not already_sent:
                notices.append(RefusalNotice(member, identity, refusal, recipient))


def _send_notice_text(job: RefusalScan, recipient_id: staff.StaffId, key: str, words: str, budget: float) -> None:
    recipient = f"staff:{recipient_id}"
    command = session_send.send_argv(
        "--to", recipient, "--recipient-key", recipient, "--from", "refused-actions",
        "--once-per-key", "--key", key, "--text", words, send_script=job.send, urgent=False)
    result = subprocess.run(command, capture_output=True, check=False, timeout=budget)
    if result.returncode and not (result.returncode == 1 and (result.stdout or b"").startswith(b"QUEUED:")):
        reason = (result.stderr or b"").decode(errors="replace").strip()
        raise OSError(f"The refusal notice failed (exit {result.returncode}). {reason}")


def _send_notice(job: RefusalScan, notice: RefusalNotice, deadline: float) -> None:
    member = notice.member
    with file_lock.exclusive(job.folder / f"{member.id}.notice.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        with _locked_state(job.folder, member.id, job.now) as state:
            refusal = state["refusals"].get(notice.identity)
            if refusal is None or notice.recipient in refusal.get("notified", []):
                return
        budget = deadline - time.monotonic()
        if budget <= 0:
            return
        identity = shlex.quote(notice.identity)
        unit = member.name
        words = (
            f"{unit} had a permission refusal.\n\n"
            f"Refusal ID: {notice.identity}\n"
            f"Command: {notice.refusal['label']}\n"
            f"Reason: {notice.refusal['reason']}\n\n"
            f"If work continues, run this command in the {unit} session.\n"
            f"{_COMMAND} resumed {identity}\n\n"
            f"If work stops and needs Nate, run this command in the {unit} session.\n"
            f'{_COMMAND} file {identity} --stopped "<what stopped>" --cause "<why it stopped>" '
            '--answer "<choice>: <what changes>" --answer "<choice>: <what changes>"\n\n'
            'Use one plain sentence for what stopped, why it stopped, and each effect. '
            'Omit tool labels, internal names, and commands.'
        )
        _send_notice_text(job, notice.recipient, notice.identity, words, budget)
        with _locked_state(job.folder, member.id, job.now) as state:
            if (refusal := state["refusals"].get(notice.identity)) is not None:
                refusal.setdefault("notified", []).append(notice.recipient)


@contextmanager
def _report_filing_fault(job: RefusalScan, member: staff.StaffRow, members: staff.StaffSnapshot) -> Generator[None]:
    """Notify the showrunner after the refusal state lock releases."""
    try:
        yield
    except update_registration.UnreadableRefusalQuestion as error:
        try:
            owner = update_registration.refusal_review_owner(member, members)
            key = "unreadable-refusal:" + hashlib.sha256(os.fsencode(error.path)).hexdigest()
            words = (f"{member.name} could not file a refusal question.\n\n"
                     f"{error}\nQuestion file: {error.path}\n"
                     "Repair the file, then ask the requester to retry filing.")
            _send_notice_text(job, owner.id, key, words, rca.send_seconds())
        except (OSError, ValueError, subprocess.SubprocessError) as send_error:
            _log_member_error(member, send_error)
        raise


def _send_notices(job: RefusalScan, notices: list[RefusalNotice]) -> None:
    if not notices:
        return
    deadline = time.monotonic() + rca.send_seconds()
    for notice in notices:
        if time.monotonic() >= deadline:
            return
        try:
            _send_notice(job, notice, deadline)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            _log_member_error(notice.member, error)


def _log_member_error(member: staff.StaffRow, error: Exception) -> None:
    print(f"refused-actions: {member.name}: {type(error).__name__}: {error}", file=sys.stderr)


def scan(job: RefusalScan, members: staff.StaffSnapshot) -> None:
    """Read refusals and send notices before repairing old questions."""
    if job.machine != staff.OWNER_MACHINE:
        return
    job.folder.mkdir(parents=True, exist_ok=True)
    notices: list[RefusalNotice] = []
    with file_lock.exclusive(job.folder / ".scan.lock", wait=False) as lock:
        if lock is file_lock.LockResult.BUSY:
            return
        _scan_members(job, members, notices)
    _send_notices(job, notices)
    with file_lock.exclusive(job.folder / ".repair.lock", wait=False) as lock:
        if lock is file_lock.LockResult.ACQUIRED:
            _repair_questions(job, members)


def filing_failures(record: update_registration.QuestionRecord, *, sources: list[Path] | None = None) -> int:
    """Read the failed scan count for the current opening."""
    path = record.path.with_suffix(".filing-failures")
    if sources is not None:
        sources.append(path)
    try:
        episode, attempts = path.read_text(encoding="ascii").split()
        return int(attempts) if episode == update_registration.staff_question_exchange_id(record.item) else 0
    except (OSError, ValueError):
        return 0


def filing_failure_limit() -> int:
    return conf.read_or_repository("the_list", missing_keys_from_repository=True).whole("refusal_repair.failed_scans")


class RetryState(Enum):
    OFF = "off"
    UNKNOWN = "unknown"


def retry_minutes() -> int | RetryState:
    """Read the repeat interval from the notifier that runs the scan."""
    root = Path(os.environ.get("NOTIFIER_STATE_DIR") or Path.home() / ".local/state/notifier")
    folder = root / "refused-actions"
    try:
        state = _notifier_values(folder / "state")
        if state.get("ENABLED") == "0" or state.get("PAUSED") == "1":
            return RetryState.OFF
        if state.get("ENABLED") == "1":
            return conf.positive_whole(_notifier_values(folder / "conf").get("EVERY", ""))
    except (OSError, ValueError):
        pass
    return RetryState.UNKNOWN


def _notifier_values(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines() if "=" in line)


def _file_question(folder: Path, record: update_registration.QuestionRecord, members: staff.StaffSnapshot) -> None:
    attempts = record.path.with_suffix(".filing-failures")
    previous_fault = record.item.get("studio_filing_error", "")
    try:
        try:
            update_registration.file_open_refusal_in_studio(record, members)
        except (OSError, ValueError, update_registration.RegistrationFailure) as error:
            print(f"refused-actions: cannot file a refusal in Studio: {error}", file=sys.stderr)
            if record.status == "open":
                episode = update_registration.staff_question_exchange_id(record.item)
                write_text_atomic(attempts, f"{episode} {filing_failures(record) + 1}\n", new_file_mode=0o600)
        else:
            attempts.unlink(missing_ok=True)
    except OSError as error:
        print(f"refused-actions: cannot save the filing attempts: {error}", file=sys.stderr)
    if record.item.get("studio_filing_error", "") != previous_fault:
        _remember_open(folder, record)


def _read_repair_record(path: Path) -> update_registration.QuestionRecord | None:
    try:
        return update_registration.read_question_record(path, path.parent.parent.name)
    except (OSError, ValueError, update_registration.RegistrationFailure) as error:
        print(f"refused-actions: cannot read a refusal question at {path}: {error}", file=sys.stderr)
        return None


def _remember_open(folder: Path, record: update_registration.QuestionRecord,
                   stamp: record_store.FileStamp | None = None) -> None:
    """Keep the source version for an open question."""
    if record.status != "open":
        return
    if record.path.parent != record_store.default_question_folder(record.owner):
        return
    marker = folder / "open-questions" / record.owner / record.path.name
    try:
        if stamp is None:
            stamp = record_store.file_stamp(record.path)
        if stamp == record_store.MISSING_STAMP:
            return
        marker.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(marker, repr(stamp) + "\n", new_file_mode=0o600)
    except OSError as error:
        print(f"refused-actions: cannot track an open question at {record.path}: {error}", file=sys.stderr)


def _repair_questions(job: RefusalScan, members: staff.StaffSnapshot) -> None:
    """File known open refusals before checking other records."""
    deadline = time.monotonic() + job.repair_seconds
    opened = _repair_open_questions(job.folder, members, deadline)
    if time.monotonic() >= deadline:
        return
    settings = conf.read_or_repository("the_list", missing_keys_from_repository=True)
    limit = settings.whole("refusal_repair.closed_records")
    cutoff = min(deadline, time.monotonic() + settings.number("refusal_repair.closed_seconds"))
    _repair_other_questions(job.folder, members, opened, limit, cutoff)


def _repair_paths(root: Path, subfolder: str, pattern: str, deadline: float) -> list[Path] | None:
    """Read the paths in order if the scan has enough time."""
    paths: list[Path] = []
    try:
        with os.scandir(root) as owners:
            for owner in owners:
                if time.monotonic() >= deadline:
                    return None
                try:
                    with os.scandir(root / owner.name / subfolder) as entries:
                        for entry in entries:
                            if time.monotonic() >= deadline:
                                return None
                            if fnmatchcase(entry.name, pattern):
                                paths.append(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        pass
    return sorted(paths) if time.monotonic() < deadline else None


def _repair_open_questions(folder: Path, members: staff.StaffSnapshot, deadline: float) -> set[Path]:
    """Check sources that have the same version as a known open question."""
    cursor = folder / ".next-open-refusal"
    try:
        following = Path(cursor.read_text(encoding="utf-8").rstrip("\n"))
    except FileNotFoundError:
        following = Path()
    markers = _repair_paths(folder / "open-questions", "", "*.md", deadline)
    if markers is None:
        return set()
    paths = [record_store.default_question_folder(staff.StaffId(marker.parent.name)) / marker.name for marker in markers]
    start = next((index for index, path in enumerate(paths) if path >= following), 0)
    opened: set[Path] = set()
    for offset in range(len(paths)):
        index = (start + offset) % len(paths)
        path, marker = paths[index], markers[index]
        if time.monotonic() >= deadline:
            write_text_atomic(cursor, f"{path}\n")
            return opened
        try:
            kept = marker.read_text(encoding="ascii").strip()
            stamp = record_store.file_stamp(path)
            if kept != repr(stamp):
                marker.unlink(missing_ok=True)
                continue
        except (OSError, UnicodeError):
            continue
        if time.monotonic() >= deadline:
            write_text_atomic(cursor, f"{path}\n")
            return opened
        if (record := _read_repair_record(path)) is not None and record.status == "open":
            opened.add(path)
            _file_question(folder, record, members)
        else:
            marker.unlink(missing_ok=True)
    cursor.unlink(missing_ok=True)
    return opened


def _repair_other_questions(folder: Path, members: staff.StaffSnapshot, opened: set[Path],
                            limit: int, deadline: float) -> None:
    """Check closed records and discover open records in bounded batches."""
    cursor = folder / ".last-closed-refusal"
    try:
        last = Path(cursor.read_text(encoding="utf-8").rstrip("\n"))
    except FileNotFoundError:
        last = Path()
    listed = _repair_paths(record_store.state_root(), "questions", "question-*-refusal-*.md", deadline)
    if listed is None:
        return
    paths = [path for path in listed if path not in opened]
    start = next((index for index, path in enumerate(paths) if path > last), 0)
    latest = None
    for offset in range(min(len(paths), limit)):
        if time.monotonic() >= deadline:
            break
        latest = paths[(start + offset) % len(paths)]
        try:
            stamp = record_store.file_stamp(latest)
        except OSError as error:
            print(f"refused-actions: cannot stat a refusal question at {latest}: {error}", file=sys.stderr)
            continue
        if time.monotonic() >= deadline:
            break
        if (record := _read_repair_record(latest)) is not None and record.status in ("open", "closed"):
            _remember_open(folder, record, stamp)
            if time.monotonic() >= deadline:
                break
            _file_question(folder, record, members)
    if latest is not None:
        write_text_atomic(cursor, f"{latest}\n")


def _scan_members(job: RefusalScan, members: staff.StaffSnapshot, notices: list[RefusalNotice]) -> None:
    eligible = [member for member in members.rows if member.kind in ("unit", "showrunner", "producer")]
    cursor = job.folder / ".next-member"
    try:
        following = cursor.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        following = ""
    index = next((i for i, row in enumerate(eligible) if row.id == following), 0)
    ordered = eligible[index:] + eligible[:index]
    for offset, member in enumerate(ordered):
        if time.monotonic() >= job.deadline:
            write_text_atomic(cursor, member.id + "\n")
            return
        local = staff.member_machine(member) in ("", job.machine)
        if not local and not (job.folder / f"{member.id}.json").is_file():
            continue
        try:
            with _locked_state(job.folder, member.id, job.now) as state:
                if local:
                    _ = _discover(state, member, job)
                _collect_notices(state, member, members, notices)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
            _log_member_error(member, error)
        if time.monotonic() >= job.deadline:
            next_member = eligible[(index + offset + 1) % len(eligible)].id
            write_text_atomic(cursor, next_member + "\n")
            return
    cursor.unlink(missing_ok=True)
    _prune_decoded(job)


def _job() -> RefusalScan:
    settings = conf.read_or_repository("stall_watch", missing_keys_from_repository=True)
    seconds = settings.number("refusal_scan_seconds")
    projects = Path(os.environ.get("STALL_WATCH_PROJECTS_DIR") or Path.home() / ".claude" / "projects")
    folder = Path(os.environ.get("STALL_WATCH_STATE_DIR") or Path.home() / ".local/state/stall-watch") / "refused-actions"
    send = Path(os.environ.get("STALL_WATCH_SEND") or session_send.SEND_SCRIPT)
    return RefusalScan(projects, folder, send, local_machine(), time.time(), time.monotonic() + seconds, seconds)


class RefusalArguments(argparse.Namespace):
    command: str = ""
    identity: str = ""
    all: bool = False
    archive: Path = Path()
    source: str = ""
    cache: Path = Path()
    action: str = ""
    why: str = ""
    answer: list[str] = []


def _file_answers(options: RefusalArguments) -> tuple[tuple[str, str], ...]:
    if not options.why.strip() or len(options.answer) < 2:
        raise ValueError("Give --why and at least two --answer options.")
    if not options.action.strip():
        raise ValueError("Give --action in simple words.")
    if not options.identity:
        raise ValueError("Give a refusal ID from pending.")
    if record_store.has_line_break(options.action):
        raise ValueError("Give --action on one line.")
    answers: list[tuple[str, str]] = []
    for value in options.answer:
        answer, _, effect = value.partition(":")
        if not answer.strip() or not effect.strip() or record_store.has_line_break(value):
            raise ValueError('Use --answer "<answer>: <what it does>" on one line.')
        answers.append((answer.strip(), effect.strip()))
    return tuple(answers)


def _unknown_refusal(discovery: Discovery) -> ValueError:
    if discovery is Discovery.INCOMPLETE:
        return ValueError("The scan is incomplete. Retry after the scan reads more transcripts.")
    return ValueError("Use pending to find a refusal ID for this staff row.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    _ = commands.add_parser("scan", help="send notices for permission refusals")
    _ = commands.add_parser("pending", help="list the current unit's refusal IDs")
    file = commands.add_parser("file", help="file a question when a refusal stops work")
    _ = file.add_argument("identity", nargs="?", default="", help="one refusal ID from pending")
    _ = file.add_argument("--stopped", "--action", dest="action", default="", metavar="SENTENCE",
                          help="Say what work stopped in one plain sentence.")
    _ = file.add_argument("--cause", "--why", dest="why", default="", metavar="SENTENCE",
                          help="Say why the work stopped in plain words. Omit the command and the tool label.")
    _ = file.add_argument("--answer", action="append", default=[], metavar="CHOICE:EFFECT",
                          help="Name the choice. After the colon, say what changes in one plain sentence.")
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
        answers = _file_answers(options) if command == "file" else ()
        if command == "resumed" and not options.all and not options.identity.strip():
            raise ValueError("Give a refusal ID from pending.")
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
        with _report_filing_fault(job, member, members), _locked_state(job.folder, member.id, job.now) as state:
            if command == "resumed" and options.all:
                _ = update_registration.close_refusal_questions(member, datetime.fromtimestamp(job.now, user_zone()))
                _set_refusal_cutoff(state, max(job.now, state["resumed_through"]))
                return 0
            discovery = _discover(state, member, job)
            if command == "pending":
                for identity, refusal in state["refusals"].items():
                    print(f"{identity} {refusal['label']}")
            elif command == "file":
                refusal = state["refusals"].get(options.identity)
                if refusal is None:
                    raise _unknown_refusal(discovery)
                draft = update_registration.RefusalQuestion(
                    options.identity, options.action.strip(), refusal["label"], refusal["reason"],
                    options.why.strip(), answers)
                card = update_registration.file_refusal_question(member, datetime.fromtimestamp(job.now, user_zone()), draft)
                _remember_open(job.folder, card)
                print(card.item.get("review_id", card.path.stem))
            else:
                identity = options.identity
                closed = update_registration.close_refusal_questions(
                    member, datetime.fromtimestamp(job.now, user_zone()), identity)
                if closed is update_registration.RefusalQuestionClose.CLOSED or identity in state["refusals"]:
                    state["resumed"][identity] = job.now
                    _discard(state, frozenset((identity,)))
                elif closed is update_registration.RefusalQuestionClose.ALREADY_CLOSED or identity in state["resumed"]:
                    print("unchanged")
                else:
                    raise _unknown_refusal(discovery)
        return 0
    except (OSError, ValueError, staff.StaffRefused, update_registration.RegistrationFailure, subprocess.SubprocessError) as error:
        print(f"refused-actions: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
