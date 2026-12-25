"""Check launch permission, then publish the backend runtime identity."""
from __future__ import annotations

from contextlib import contextmanager, ExitStack, redirect_stderr, redirect_stdout
from collections.abc import Callable, Generator
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import StrEnum
import io
import hashlib
from importlib import import_module
import json
import re
import sys
from enum import Enum
from pathlib import Path
from typing import BinaryIO, cast

from scripts.agents import remote, worker_lifecycle
from scripts.herdr import pane_launch
from scripts.lib import unit_runs
from scripts.lib.transcripts import (
    claude_transcript_candidates, codex_rollouts, discover_claude_config_dirs, open_transcript, uncompressed_path,
)
from scripts.lib.transcripts import transcript_source as transcript_file
from scripts.production import staff, session_staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.agents.stop_results import ReleaseSource, SourceReleased


UNKNOWN_LAUNCH_HOME = staff.HomeUnknown()


class AdmissionRefused(ValueError):
    """Permission or native publication failed; no work may be dispatched."""


class RunOwnerUnavailable(ValueError):
    """The run records identify no staff owner."""


@dataclass(frozen=True)
class NewWorkerSlot:
    """The slot has no staff row yet."""


@dataclass(frozen=True)
class ExistingWorkerSlot:
    row: staff.StaffRow


@dataclass(frozen=True)
class NoFamilyHandoff:
    """The destination does not need a transcript handoff."""


@dataclass(frozen=True)
class TranscriptHandoff:
    extract: Path
    source: Path

    def opening(self, assignment: str = "") -> str:
        return (f"Read the transcript extract: {self.extract}\n"
                + f"{HANDOFF_SOURCE_PREFIX}{self.source}\n"
                + "Read the full transcript only when the extract does not answer your question.\n" + assignment)


@dataclass(frozen=True)
class TranscriptUnavailable:
    reason: str


@dataclass(frozen=True)
class CatchUpHandoff:
    context: Path

    def opening(self) -> str:
        return f"Read the catch-up context in {json.dumps(str(self.context))}."


FamilyHandoff = NoFamilyHandoff | TranscriptHandoff | TranscriptUnavailable | CatchUpHandoff


@dataclass(frozen=True)
class WorkerStartAllowed:
    """Parent, worker name and role passed the read-only start checks."""

    name: str
    parent: staff.StaffId
    run: Path
    slot: NewWorkerSlot | ExistingWorkerSlot

    @property
    def lock_reference(self) -> staff.StaffId:
        return self.slot.row.id if isinstance(self.slot, ExistingWorkerSlot) else self.parent


class SwitchState(StrEnum):
    NO_RECORD = ""
    CREATION_INTENT_RECORDED = "prepared"
    DISPATCH_IN_FLIGHT = "sending"
    ASSIGNMENT_ACCEPTED = "accepted"


class DispatchOwner(StrEnum):
    TURN_SUBMISSION = "turn_submission"


class SourceConversation(Enum):
    """Choose what a new native session receives from the earlier one."""

    HAND_OFF = "a family change gives the new session an extract"
    KEEP_HANDOFF = "a session with no prompt gives its place to a new session and keeps the saved extract"
    FROM_REPLACED = "a repair gets an extract of the session that a stopped start replaced"
    LEAVE = "new work starts an empty session"


@dataclass(frozen=True)
class DispatchRecord:
    assignment_id: str
    state: SwitchState


@dataclass(frozen=True)
class PublishedWorker:
    """The backend's native identity and membership are durably published."""

    row: staff.StaffRow
    handoff: FamilyHandoff = field(default_factory=NoFamilyHandoff)


@dataclass(frozen=True)
class DestinationStopped:
    """Cleanup stopped the destination agent and kept its shell."""


@dataclass(frozen=True)
class DestinationRetained:
    """Cleanup could not safely stop the destination agent."""

    pane: str
    reason: str


@dataclass(frozen=True)
class NoDestinationToStop:
    """No destination started, or the caller owns its cleanup."""


CleanupOutcome = DestinationStopped | DestinationRetained | NoDestinationToStop


def parent(record: staff.StaffSnapshot, sources: session_staff.MemberSources | None = None, *,
           staff_id: str = "", production: str = "", unit: str = "",
           run: Path | None = None) -> staff.StaffRow:
    """Resolve the recorded run owner before the caller."""
    if run is not None:
        try:
            state = worker_lifecycle.read_json_object(run / unit_runs.STATE_FILE)
        except (OSError, ValueError) as error:
            unit_runs.report_anomaly(f"anomaly: {error}".replace("\n", " "))
            state = {}
        owner = unit_runs.run_owner(state, record)
        if isinstance(owner, staff.StaffRow) and base_kind(owner.kind) in ("unit", "showrunner"):
            return owner
    if unit:
        found = session_staff.unit_match(session_staff.ObservedUnit(unit), record)
        if isinstance(found, session_staff.MemberFound):
            return found.row
        if production:
            sources = sources if sources is not None else session_staff.member_sources()
            found = sources.member(session_staff.UnitMember(production, unit), record)
            if isinstance(found, session_staff.MemberFound):
                return found.row
    row = record.owner_of(staff_id) if staff_id else None
    if row is not None and base_kind(row.kind) in ("unit", "showrunner"):
        return row
    if production:
        sources = sources if sources is not None else session_staff.member_sources()
        found = sources.member(session_staff.ShowrunnerMember(production), record)
        if isinstance(found, session_staff.MemberFound):
            return found.row
    error = RunOwnerUnavailable if run is not None else ValueError
    if unit or production:
        raise error(f"no unit staff row for {unit}" if unit else f"no showrunner staff row for {production}")
    raise error(f"this run has no owner because {unit_runs.STATE_FILE} names no staff row"
                if run is not None else "the caller has no staff row and names no unit or production")


def cleanup_parent(record: staff.StaffSnapshot, run: Path,
                   prepared: unit_runs.PreparedRunEnded | unit_runs.CleanupOwnerFromState,
                   ) -> staff.StaffRow:
    if not isinstance(prepared, unit_runs.PreparedRunEnded) or run.resolve() != prepared.run:
        return parent(record, run=run)
    if ((run / unit_runs.STATE_FILE).exists(follow_symlinks=False)
            or any(unit_runs.points_to_run(row, run) for row in record.rows)):
        raise RunOwnerUnavailable(f"{run}: the prepared run changed before cleanup")
    owner = record.by_id(prepared.owner)
    if owner is None or base_kind(owner.kind) not in ("unit", "showrunner"):
        raise RunOwnerUnavailable(f"{run}: the verified cleanup owner is unavailable")
    return owner


def find_worker(record: staff.StaffSnapshot, owner: staff.StaffId, name: str) -> staff.StaffRow | None:
    """Find the named worker under its staff parent."""
    return next((row for row in record.children(owner, "worker") if name in (row.name, row.id)), None)


def admit(name: str, run: Path, *, reference: str = "") -> WorkerStartAllowed:
    """Refuse before starting a backend or taking lifecycle, inbox or roster locks."""
    try:
        record = staff.snapshot()
        if reference:
            existing = record.by_id(staff.StaffId(reference))
            if existing is None or base_kind(existing.kind) != "worker" or not isinstance(existing.parent, staff.ReportsTo):
                raise AdmissionRefused(f"{reference}: no worker staff row")
            return WorkerStartAllowed(existing.name, existing.parent.id, run, ExistingWorkerSlot(existing))
        owner = parent(record, staff_id=staff.runtime_id(), run=run)
        _ = staff.WorkerName.parse(name)
        if isinstance(owner.worktree, staff.RemovedWorktree):
            print(f"staff: {name}: parent {owner.id} is retired; admission continues", file=sys.stderr)
        existing = find_worker(record, owner.id, name)
        return WorkerStartAllowed(name, owner.id, run, ExistingWorkerSlot(existing) if existing else NewWorkerSlot())
    except worker_lifecycle.OperationDeadlineExpired:
        raise
    except (staff.StaffRefused, staff.StaffUnreadable, staff.StaffNotFound, OSError, ValueError) as error:
        raise AdmissionRefused(f"staff: {name}: not opened: {error}".replace("\n", " ")) from error


def admit_switch_worker(expected: staff.StaffRow, run: Path) -> WorkerStartAllowed:
    """Check the continuing worker and its run before stopping its source."""
    if base_kind(expected.kind) != "worker":
        raise AdmissionRefused(f"{expected.id}: the member is not a worker")
    try:
        record = staff.authority_snapshot()
        row = record.by_id(expected.id)
        if (row is None or row.kind != expected.kind
                or (row.name, row.current_session, row.ownership, row.role, row.parent, row.paused, row.exited)
                != (expected.name, expected.current_session, expected.ownership, expected.role, expected.parent,
                    expected.paused, expected.exited)):
            raise AdmissionRefused(f"{expected.id}: worker owner changed")
        if (isinstance(row.job_binding, staff.DocumentJobBinding)
                or isinstance(row.role, staff.KnownWorkerRole) and row.role.value in ("astra-designer", "astra-reviewer")):
            raise AdmissionRefused(f"{row.name}: document jobs keep their family\n" +
                                   "The saved launch and document access rules use that family.")
        if not isinstance(row.role, staff.KnownWorkerRole):
            raise AdmissionRefused(f"{row.name}: dispatch role is unavailable")
        if not isinstance(row.parent, staff.ReportsTo) or record.by_id(row.parent.id) is None:
            raise AdmissionRefused(f"{row.name}: worker parent is unavailable")
        run_owner = unit_runs.run_owner(unit_runs.read_run_fields(run, strict=True), record)
        if isinstance(run_owner, staff.StaffRow) and run_owner.id != row.parent.id:
            raise AdmissionRefused(f"{row.name}: the worker run belongs to another member")
        return WorkerStartAllowed(row.name, row.parent.id, run, ExistingWorkerSlot(row))
    except AdmissionRefused:
        raise
    except (OSError, ValueError) as error:
        raise AdmissionRefused(f"{expected.name}: cannot check worker admission: {error}") from error


def publish_switch_worker(allowed: WorkerStartAllowed, fenced: staff.StaffRow, destination: str,
                          proof: staff.NativeOwnerStart, *, launch_home: staff.SessionHome) -> PublishedWorker:
    """Publish the verified worker before its controller releases work."""
    if (not isinstance(allowed.slot, ExistingWorkerSlot)
            or (fenced.id, fenced.kind, fenced.name, fenced.parent, fenced.role, fenced.current_session)
            != (allowed.slot.row.id, allowed.slot.row.kind, allowed.name, staff.ReportsTo(allowed.parent),
                allowed.slot.row.role, allowed.slot.row.current_session)):
        raise AdmissionRefused(f"{allowed.name}: the fenced worker does not match admission")
    row = staff.publish_switch_owner(fenced, staff.native_id(destination), proof, home=launch_home)
    return PublishedWorker(row)


def member(run: Path, name: str, record: staff.StaffSnapshot | None = None) -> staff.StaffRow | None:
    record = record if record is not None else staff.local_snapshot()
    owner = parent(record, staff_id=staff.runtime_id(), run=run)
    return find_worker(record, owner.id, name)


def codex_transcript_source(thread_id: str, home: Path) -> Path:
    """Find the newest transcript for the named Codex thread and account."""
    roots = (home / "sessions", home / "archived_sessions")
    paths = [path for root in roots for path in codex_rollouts(root, thread_id)]
    if not paths:
        raise ValueError("no source transcript found")
    return max(paths, key=lambda path: path.stat().st_mtime)


def transcript_source(row: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend) -> Path:
    if isinstance(backend, staff.CodexBackend):
        return codex_transcript_source(row.current_session, backend.codex_home)
    from scripts.message import sessions
    paths = sessions.transcript_locations(row.current_session)
    if not paths:
        raise ValueError("no source transcript found")
    return max(paths, key=lambda path: path.stat().st_mtime)


def has_transcript(row: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> bool:
    """A session that got no prompt can have no transcript. An unreadable Claude home raises OSError."""
    if not isinstance(backend, staff.BackendUnavailable):
        try:
            return transcript_source(row, backend).is_file()
        except ValueError:
            if isinstance(backend, staff.CodexBackend):
                return False
    elif isinstance(row.home, staff.SessionHome):
        home = row.home.path
        if any(True for folder in ("sessions", "archived_sessions") for _ in codex_rollouts(home / folder, row.current_session)):
            return True
    directories, unreadable = discover_claude_config_dirs()
    if unreadable is not None:
        raise OSError(str(unreadable)) from unreadable
    for directory in directories:
        try:
            candidates = tuple(claude_transcript_candidates(directory, row.current_session))
        except FileNotFoundError:
            continue
        for candidate in candidates:
            try:
                _ = transcript_file(candidate).stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            return True
    return False


def reply_ends_dispatch(reply: str, dispatch_id: str) -> bool:
    """Accept a final DONE line with at most one period after the dispatch id."""
    lines = reply.rstrip().splitlines()
    marker = f"DONE {dispatch_id}"
    return bool(lines and lines[-1] in (marker, marker + "."))


def transcript_entry(fields: dict[str, object], changed: set[str] | None, *, include_meta_user: bool = False) -> str:
    if fields.get("isMeta") is True and not (include_meta_user and fields.get("type") == "user"):
        return ""
    if isinstance(fields.get("message"), dict) and fields.get("type") not in ("user", "assistant"):
        return ""
    raw = fields.get("message", fields.get("payload", {}))
    if not isinstance(raw, dict):
        return ""
    message = cast(dict[str, object], raw)
    if fields.get("type") == "response_item" and message.get("type") == "agent_message":
        return ""
    role = message.get("role", fields.get("type"))
    if message.get("type") in ("user_message", "agent_message"):
        role = "user" if message["type"] == "user_message" else "assistant"
    content = message.get("content", message.get("message", message.get("text", "")))
    parts = cast(list[object], content) if isinstance(content, list) else [content]
    text: list[str] = []
    for part in parts:
        if isinstance(part, str):
            text.append(part)
        elif isinstance(part, dict):
            block = cast(dict[str, object], part)
            if block.get("type") in ("text", "input_text", "output_text") and isinstance(block.get("text"), str):
                text.append(str(block["text"]))
            if changed is not None:
                _changed_files(block, changed)
    if changed is not None:
        _changed_files(message, changed)
    final = message.get("stop_reason") not in ("tool_use", "max_tokens") and message.get("phase") != "commentary"
    return f"{role}:\n" + "\n".join(text) if role in ("user", "assistant") and text and (role == "user" or final) else ""


HANDOFF_SOURCE_PREFIX = "Full source transcript: "


@dataclass(frozen=True)
class TornTranscriptRecord:
    """A transcript line is invalid or incomplete."""


@dataclass(frozen=True)
class IncompleteTranscriptTail(TornTranscriptRecord):
    """The last transcript line has no newline yet."""


class TranscriptRecordBoundary(Enum):
    ALL_RECORDS = "include the final record without a newline"
    COMPLETE_LINES = "read only records that end with a newline"
    COMPLETE_LINES_WITH_TAIL = "read complete lines and report any incomplete final line"


def transcript_records(source: Path, *, offset: int = 0,
                       decode_timeout: float | None = None,
                       boundary: TranscriptRecordBoundary = TranscriptRecordBoundary.ALL_RECORDS
                       ) -> Generator[dict[str, object] | TornTranscriptRecord]:
    """Read transcript records from the supplied byte boundary."""
    with open_transcript(source, decode_timeout=decode_timeout) as stream:
        yield from transcript_stream_records(stream, offset=offset, boundary=boundary)


def transcript_stream_records(stream: BinaryIO, *, offset: int = 0,
                              boundary: TranscriptRecordBoundary = TranscriptRecordBoundary.ALL_RECORDS,
                              checkpoint: Callable[[int], None] | None = None,
                              ) -> Generator[dict[str, object] | TornTranscriptRecord]:
    """Read records from the supplied byte boundary in an open transcript."""
    _ = stream.seek(offset)
    for line in stream:
        if checkpoint is not None:
            checkpoint(offset)
            if line.endswith(b"\n"):
                offset += len(line)
        if boundary is not TranscriptRecordBoundary.ALL_RECORDS and not line.endswith(b"\n"):
            if boundary is TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL:
                yield IncompleteTranscriptTail()
            break
        record = transcript_record(line)
        if record is not None:
            yield record
    if checkpoint is not None:
        checkpoint(offset)


def transcript_record(line: bytes) -> dict[str, object] | TornTranscriptRecord | None:
    """Decode one line and ignore JSON values that are not records."""
    try:
        fields = cast(object, json.loads(line))
    except (ValueError, RecursionError):
        return TornTranscriptRecord()
    return cast(dict[str, object], fields) if isinstance(fields, dict) else None


def transcript_entries(source: Path, changed: set[str]) -> Generator[str | TornTranscriptRecord]:
    for fields in transcript_records(source):
        yield fields if isinstance(fields, TornTranscriptRecord) else transcript_entry(fields, changed)


def _normal_turn_end(fields: dict[str, object]) -> bool:
    if fields.get("type") == "system" and fields.get("subtype") == "turn_duration":
        return True
    payload = fields.get("payload")
    return (fields.get("type") == "event_msg" and isinstance(payload, dict)
            and cast(dict[str, object], payload).get("type") == "task_complete")


def turn_ended_with_reply(source: Path) -> bool:
    """The last input got a final reply and a normal turn end; a stopped or aborted turn gives False."""
    replied = ended = False
    for fields in transcript_records(source):
        if isinstance(fields, TornTranscriptRecord):
            raise ValueError("the transcript has unreadable records")
        entry = transcript_entry(fields, None)
        if entry.startswith("user:\n"):
            replied = ended = False
        elif entry.startswith("assistant:\n"):
            replied = True
        elif _normal_turn_end(fields):
            ended = replied
    return ended


def conversation_entries(row: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend,
                         changed: set[str]) -> Generator[str | TornTranscriptRecord]:
    """Read a conversation; Claude has no entries before its first transcript."""
    try:
        source = transcript_source(row, backend)
    except ValueError as error:
        if isinstance(backend, staff.ClaudeBackend) and str(error) == "no source transcript found":
            return
        raise
    yield from transcript_entries(source, changed)


def handoff_path(run: Path, row: staff.StaffRow) -> Path:
    return run / f"{row.id}.handoff.md"


class NoRestoredAssignment(Enum):
    NONE = "no restored assignment"


def restored_handoff(run: Path, worker: staff.StaffId) -> CatchUpHandoff | NoFamilyHandoff | NoRestoredAssignment:
    """Read the handoff for the worker's restored assignment."""
    from scripts.direct import pass_record, recorder_state

    try:
        state = recorder_state.read_state(pass_record.state_path(run))
    except FileNotFoundError:
        return NoRestoredAssignment.NONE
    handoff: CatchUpHandoff | NoFamilyHandoff | NoRestoredAssignment = NoRestoredAssignment.NONE
    for passed in pass_record.open_passes(state).values():
        recovery = pass_record.object_dict(passed.get("assignment_recovery")) or {}
        if passed.get("worker_id") != worker or not recovery:
            continue
        handoff = NoFamilyHandoff()
        completion = pass_record.string(recovery.get("completion_id"))
        if (path := pass_record.string(recovery.get("catch_up_file"))) and completion and (
                pass_record.assignment_delivery_state(passed, completion) is pass_record.AssignmentDeliveryState.ACCEPTED):
            context = Path(path)
            hashes = pass_record.object_dict(recovery.get("artifact_hashes")) or {}
            try:
                if (context.is_absolute() and not context.is_symlink() and context.resolve().is_relative_to(run.resolve())
                        and hashlib.sha256(context.read_bytes()).hexdigest() == hashes.get(path)):
                    return CatchUpHandoff(context)
            except OSError:
                pass
    return handoff


def catch_up_context(row: staff.StaffRow) -> bytes:
    """Read the compacted context without adding earlier turns."""
    from scripts.agents import catch_up
    from scripts.lib import conf
    from scripts.lib.user_zone import user_zone

    if not is_test_kind(row.kind) or not isinstance(row.ownership, staff.RecordedOwnership):
        return b""
    prefix = "codex" if row.ownership.family == "codex" else "session"
    try:
        source = catch_up.find_transcript(f"{prefix}:{row.current_session}")
    except catch_up.NoSavedTranscript:
        return b""
    settings = conf.read("catch_up")
    # A zero minimum disables the reader's earlier-turn fill.
    blocks = catch_up.blocks_since_compaction(source, 0, settings.whole("window_bytes"))
    chars, tool_chars = settings.whole("message_chars"), settings.whole("tool_chars")
    zone = user_zone()
    return "\n".join(catch_up.render(block, chars, tool_chars, zone) for block in blocks).encode()


def _write_extract(row: staff.StaffRow, run: Path, backend: staff.ClaudeBackend | staff.CodexBackend) -> TranscriptHandoff:
    """Extract assignments, final replies, and changed paths without tool bodies."""
    from scripts.lib.atomic_file import write_text_atomic

    messages: list[str] = []
    changed: set[str] = set()
    malformed = False
    source = transcript_source(row, backend)
    for entry in transcript_entries(source, changed):
        if isinstance(entry, TornTranscriptRecord):
            malformed = True
        elif entry and (not messages or messages[-1] != entry):
            messages.append(entry)
    if not messages:
        raise ValueError("source transcript has no assignments or final replies")
    source = uncompressed_path(source)
    run.mkdir(parents=True, exist_ok=True)
    extract = handoff_path(run, row)
    write_text_atomic(extract, f"{HANDOFF_SOURCE_PREFIX}{source}\n\n" + "\n\n".join(messages) + "\n\nChanged files:\n" + "\n".join(sorted(changed)) + "\n")
    if malformed:
        print(f"anomaly: {row.name}: malformed transcript record", file=sys.stderr)
    return TranscriptHandoff(extract, source)


def extract_transcript(row: staff.StaffRow, run: Path, backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> FamilyHandoff:
    """Write the extract, or report why the transcript gives none."""
    try:
        if isinstance(backend, staff.BackendUnavailable):
            raise ValueError("backend unavailable")
        return _write_extract(row, run, backend)
    except (OSError, ValueError) as error:
        reason = str(error).replace("\n", " ")
        print(f"anomaly: {row.name}: transcript extract: {reason}", file=sys.stderr)
        return TranscriptUnavailable(reason)


_JS_ESCAPE = re.compile(r"\\(?:u\{[0-9a-fA-F]{1,6}\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])")
_JS_CONTROLS = {"0": "\0", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
                "\n": "", "\r": "", "\r\n": "", "\u2028": "", "\u2029": ""}


def _decode_patch_literal(value: str) -> str | None:
    def decode(match: re.Match[str]) -> str:
        escape = match[0][1:]
        if len(escape) > 1 and escape[0] in "ux":
            codepoint = int(escape[1:].strip("{}"), 16)
            return chr(codepoint) if codepoint <= 0x10FFFF else match[0]
        return _JS_CONTROLS.get(escape, escape)

    decoded = _JS_ESCAPE.sub(decode, value[1:-1])
    try:
        return decoded.encode("utf-16-le", errors="surrogatepass").decode("utf-16-le")
    except UnicodeDecodeError:
        return None


def _changed_files(message: dict[str, object], changed: set[str]) -> None:
    from scripts.direct.phase_reservation import patch_paths
    from scripts.usage import rollouts
    arguments = message.get("input", message.get("arguments", {}))
    if message.get("name") in ("Edit", "Write", "MultiEdit") and isinstance(arguments, dict):
        path = cast(dict[str, object], arguments).get("file_path")
        if isinstance(path, str):
            changed.add(path)
    if not isinstance(arguments, str):
        return
    if message.get("name") in ("apply_patch", "functions.apply_patch"):
        changed.update(patch_paths(arguments))
    elif rollouts.is_edit({"type": "response_item", "payload": {"type": "custom_tool_call", "input": arguments}}):
        visible = rollouts.javascript_without_string_literals(arguments)
        for call in re.finditer(r"\b(?:tools\.)?apply_patch\s*\(", visible):
            literal = re.match(r'''\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)''', arguments[call.end():], re.DOTALL)
            if literal and (decoded := _decode_patch_literal(literal.group(1))) is not None:
                changed.update(patch_paths(decoded))


def assignment_id(prompt: Path) -> str:
    """Identify an existing assignment artifact across launcher retries."""
    return hashlib.sha256(str(prompt.resolve()).encode() + str(prompt.stat().st_mtime_ns).encode() + prompt.read_bytes()).hexdigest()


def switch_record_path(run: Path, name: str) -> Path:
    """Keep native switch state separate from saved Claude launcher records."""
    return run / f"native_switch_{name}.json"


def dispatch_record(run: Path, name: str, *, report_anomaly: bool = True) -> DispatchRecord:
    path = switch_record_path(run, name)
    fields = worker_lifecycle.read_worker_state(path)
    try:
        return DispatchRecord(str(fields.get("assignment_id", "")),
                              SwitchState(fields.get("dispatch_state", SwitchState.NO_RECORD)))
    except ValueError:
        if report_anomaly:
            print(f"anomaly: {name}: unknown dispatch_state {fields.get('dispatch_state')!r}; using NO_RECORD", file=sys.stderr)
        return DispatchRecord(str(fields.get("assignment_id", "")), SwitchState.NO_RECORD)


def dispatch_pending(run: Path, name: str, prompt: Path) -> bool:
    try:
        record = dispatch_record(run, name)
    except (OSError, worker_lifecycle.WorkerStateUnreadable) as error:
        print(f"anomaly: {name}: {error}".replace("\n", " "), file=sys.stderr)
        return False
    return record.assignment_id == assignment_id(prompt) and record.state is not SwitchState.ASSIGNMENT_ACCEPTED


def record_dispatch(allowed: WorkerStartAllowed, request: str, state: SwitchState, *, expected_request: str = "") -> None:
    path = switch_record_path(allowed.run, allowed.name)
    with worker_lifecycle.locked_state(path) as handle:
        entry = handle.read_object()
        if expected_request and entry.get("assignment_id") != expected_request:
            return
        entry.update(assignment_id=request, dispatch_state=state)
        if isinstance(allowed.slot, ExistingWorkerSlot):
            entry["staff_id"] = allowed.slot.row.id
        handle.publish(json.dumps(entry, indent=2, sort_keys=True))


@dataclass(frozen=True)
class ReplacedSession:
    """The staff row with the session that ran the last pass, and the backend of that session."""

    row: staff.StaffRow
    backend: staff.ClaudeBackend | staff.CodexBackend


def _prompted_backend(row: staff.StaffRow, backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable
                      ) -> staff.ClaudeBackend | staff.CodexBackend | None:
    """Find the backend of a session that got a prompt. A transcript that is unreadable counts as prompted."""
    candidates: tuple[staff.ClaudeBackend | staff.CodexBackend, ...]
    if isinstance(backend, staff.BackendUnavailable):
        homes = (staff.CodexBackend(row.home.path),) if isinstance(row.home, staff.SessionHome) else ()
        candidates = (*homes, staff.ClaudeBackend())
    else:
        candidates = (backend,)
    for candidate in candidates:
        try:
            source = transcript_source(row, candidate)
        except ValueError:
            continue
        except OSError:
            return candidate
        try:
            if any(isinstance(entry, str) and entry for entry in transcript_entries(source, set())):
                return candidate
        except (OSError, ValueError):
            return candidate
    return None


def _save_replaced_session(run: Path, row: staff.StaffRow,
                           backend: staff.ClaudeBackend | staff.CodexBackend | staff.BackendUnavailable) -> None:
    """Keep the session of the last pass until the next pass begins. A later empty session does not replace it."""
    prompted = _prompted_backend(row, backend)
    if prompted is None:
        return
    with worker_lifecycle.locked_state(switch_record_path(run, row.name)) as handle:
        entry = handle.read_object()
        if entry.get("replaced_session") and entry.get("replaced_staff_id") == row.id:
            return
        entry.update(replaced_staff_id=row.id, replaced_session=row.current_session,
                     replaced_codex_home=str(prompted.codex_home) if isinstance(prompted, staff.CodexBackend) else "")
        handle.publish(json.dumps(entry, indent=2, sort_keys=True))


def forget_replaced_session(run: Path, name: str) -> None:
    """Remove the saved session when a pass begins, because the current session runs that pass."""
    path = switch_record_path(run, name)
    if "replaced_session" not in worker_lifecycle.read_worker_state(path):
        return
    with worker_lifecycle.locked_state(path) as handle:
        entry = handle.read_object()
        for key in ("replaced_session", "replaced_staff_id", "replaced_codex_home"):
            _ = entry.pop(key, None)
        handle.publish(json.dumps(entry, indent=2, sort_keys=True))


def replaced_session(run: Path, row: staff.StaffRow) -> ReplacedSession | None:
    """Read the session that a repair continues when a stopped start replaced it and no saved extract applies."""
    try:
        fields = worker_lifecycle.read_worker_state(switch_record_path(run, row.name))
        session = fields.get("replaced_session")
        if (not isinstance(session, str) or not session or session == row.current_session or fields.get("replaced_staff_id") != row.id
                or dispatch_record(run, row.name, report_anomaly=False).state is not SwitchState.NO_RECORD):
            return None
        home = fields.get("replaced_codex_home")
        backend = staff.CodexBackend(Path(home)) if isinstance(home, str) and home else staff.ClaudeBackend()
        replaced = ReplacedSession(replace(row, current_session=staff.native_id(session)), backend)
        _ = transcript_source(replaced.row, backend)
        return replaced
    except (OSError, ValueError, staff.StaffRefused) as error:
        reason = " ".join(str(error).splitlines())
        raise AdmissionRefused(f"{row.name}: cannot read the conversation of the last pass: {reason}") from error


def _extract_replaced(run: Path, row: staff.StaffRow) -> TranscriptHandoff:
    replaced = replaced_session(run, row)
    if replaced is None:
        raise AdmissionRefused(f"{row.name}: the replaced session changed before startup")
    try:
        return _write_extract(replaced.row, run, replaced.backend)
    except (OSError, ValueError) as error:
        reason = " ".join(str(error).splitlines())
        raise AdmissionRefused(f"{row.name}: cannot read the conversation of the last pass: {reason}") from error


def publish_created(allowed: WorkerStartAllowed, identity: str,
                    cleanup: Callable[[str], CleanupOutcome], *, family: staff.NativeFamily,
                    launch_home: staff.SessionHome | staff.HomeUnknown = UNKNOWN_LAUNCH_HOME
                    ) -> PublishedWorker:
    with _cleanup_on_failure(cleanup, identity):
        if isinstance(allowed.slot, ExistingWorkerSlot) and isinstance(allowed.slot.row.ownership, staff.RecordedOwnership):
            # The start callback returns the native ID proved by the registry or pane.
            owner_start = staff.NativeOwnerStart(family, remote.local_machine(), datetime.now(timezone.utc))
            return publish(allowed, identity, launch_home=launch_home, owner_start=owner_start)
        return publish(allowed, identity, launch_home=launch_home)


@contextmanager
def _cleanup_on_failure(cleanup: Callable[[str], CleanupOutcome], identity: str = "") -> Generator[None]:
    """Use the same cleanup for failed launch proof and failed publication."""
    try:
        yield
    except BaseException as error:
        outcome = cleanup(identity)
        if isinstance(outcome, DestinationRetained) and isinstance(error, Exception):
            raise AdmissionRefused(f"{error}; destination pane {outcome.pane} retained: {outcome.reason}") from error
        raise


@contextmanager
def worker_operation(allowed: WorkerStartAllowed) -> Generator[None]:
    """Lock the existing row or the new slot before checking membership."""
    try:
        with ExitStack() as locks:
            if isinstance(allowed.slot, NewWorkerSlot):
                key = hashlib.sha256(f"{allowed.parent}:{allowed.name}".encode()).hexdigest()
                _ = locks.enter_context(staff.slot_operation(key, allowed.name))
                row = find_worker(staff.local_snapshot(), allowed.parent, allowed.name)
            else:
                row = allowed.slot.row
            if row is not None:
                _ = locks.enter_context(staff.row_operation(row.id))
            yield
    except staff.StaffRefused as error:
        raise AdmissionRefused(str(error)) from error


def switch_worker(allowed: WorkerStartAllowed, family: staff.NativeFamily, *,
                  start: Callable[[FamilyHandoff], str],
                  dispatch: Callable[[PublishedWorker], SwitchState] | DispatchOwner,
                  cleanup: Callable[[str], CleanupOutcome], request: str = "",
                  launch_home: staff.SessionHome | staff.HomeUnknown = UNKNOWN_LAUNCH_HOME,
                  conversation: SourceConversation = SourceConversation.HAND_OFF,
                  last_run: Path | None = None) -> PublishedWorker:
    """Hold the row through publication and dispatch acceptance, then release it.

    last_run is the run of the worker's last pass, if it is not the run of this start.
    """
    with worker_operation(allowed):
        handoff: FamilyHandoff = NoFamilyHandoff()
        record = staff.local_snapshot()
        row = (record.by_id(allowed.slot.row.id) if isinstance(allowed.slot, ExistingWorkerSlot)
               else find_worker(record, allowed.parent, allowed.name))
        if row is not None:
            allowed = WorkerStartAllowed(row.name, allowed.parent, allowed.run, ExistingWorkerSlot(row))
        if isinstance(allowed.slot, ExistingWorkerSlot) and row is None:
            raise AdmissionRefused(f"{allowed.slot.row.id}: source staff row is missing")
        backend = staff.backend(row) if row is not None else staff.BACKEND_UNAVAILABLE
        hand_off = conversation is SourceConversation.HAND_OFF
        same = hand_off and not isinstance(backend, staff.BackendUnavailable) and backend.family == family
        prior = dispatch_record(allowed.run, allowed.name)
        request = request or (hashlib.sha256(f"{allowed.slot.row.id}:{family}".encode()).hexdigest()
                              if isinstance(allowed.slot, ExistingWorkerSlot) else "")
        restored = (restored_handoff(allowed.run, row.id)
                    if conversation is not SourceConversation.LEAVE and row is not None and is_test_kind(row.kind)
                    else NoRestoredAssignment.NONE)
        if isinstance(restored, CatchUpHandoff):
            handoff = restored
        retry = bool(request and prior.assignment_id == request)
        if same and retry:
            assert row is not None
            if prior.state is SwitchState.ASSIGNMENT_ACCEPTED:
                print("unchanged")
                return PublishedWorker(row)
            if restored is NoRestoredAssignment.NONE:
                extract = handoff_path(allowed.run, row)
                try:
                    with extract.open(encoding="utf-8") as saved:
                        source = uncompressed_path(Path(saved.readline().removeprefix(HANDOFF_SOURCE_PREFIX).strip()))
                    handoff = TranscriptHandoff(extract, source)
                except OSError as error:
                    print(f"anomaly: {row.name}: transcript extract: {error}".replace("\n", " "), file=sys.stderr)
                    handoff = TranscriptUnavailable(str(error))
        else:
            if row is not None and not same:
                if restored is NoRestoredAssignment.NONE:
                    if conversation is SourceConversation.FROM_REPLACED:
                        handoff = _extract_replaced(allowed.run, row)
                    elif hand_off:
                        handoff = extract_transcript(row, allowed.run, backend)
                if isinstance(dispatch, DispatchOwner):
                    _save_replaced_session(last_run or allowed.run, row, backend)
                release_source = cast(ReleaseSource, import_module("scripts.agents.stop_resume").release_source)
                released = release_source(row, backend)
                if not isinstance(released, SourceReleased):
                    raise AdmissionRefused(released.reason)
                retry = True
            match conversation:
                case SourceConversation.HAND_OFF | SourceConversation.FROM_REPLACED:
                    # Failed new work can leave the same request with no record.
                    if retry and (prior.assignment_id != request or prior.state is SwitchState.NO_RECORD):
                        record_dispatch(allowed, request, SwitchState.CREATION_INTENT_RECORDED)
                case SourceConversation.KEEP_HANDOFF:
                    # The record of the stopped start tells the dispatch if the saved extract applies.
                    pass
                case SourceConversation.LEAVE:
                    # An earlier family change in this run must not add its extract to the new work.
                    for run in dict.fromkeys((allowed.run, last_run or allowed.run)):
                        record_dispatch(replace(allowed, run=run), request, SwitchState.NO_RECORD)
            with _cleanup_on_failure(cleanup):
                identity = start(handoff)
            row = publish_created(allowed, identity, cleanup, family=family, launch_home=launch_home).row
        published = PublishedWorker(row, handoff)
        if not isinstance(dispatch, DispatchOwner):
            state = dispatch(published)
            if retry:
                record_dispatch(allowed, request, state, expected_request=request)
        return published


def publish(allowed: WorkerStartAllowed, runtime_id: str, *,
            launch_home: staff.SessionHome | staff.HomeUnknown = UNKNOWN_LAUNCH_HOME,
            owner_start: staff.NativeOwnerStart | staff.UnprovedNativeStart = staff.UNPROVED_NATIVE_START
            ) -> PublishedWorker:
    """Publish the session and its supplied launch home before dispatch."""
    try:
        identity = staff.native_id(runtime_id)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if isinstance(allowed.slot, ExistingWorkerSlot):
                source = allowed.slot.row
                if isinstance(source.ownership, staff.RecordedOwnership):
                    if source.current_session != identity and isinstance(owner_start, staff.UnprovedNativeStart):
                        from scripts.herdr import herdr

                        live = herdr.read_conversation(identity)
                        if isinstance(live, herdr.LiveConversation):
                            owner_start = staff.NativeOwnerStart(live.kind, remote.local_machine(), datetime.now(timezone.utc))
                    row = staff.update_current_session(source.current_session, identity,
                                                       expected_owner=source, owner_start=owner_start)
                else:
                    row = staff.update_current_session(source.current_session, identity)
            else:
                row = staff.ensure_worker(identity, allowed.name, allowed.parent)
            if isinstance(launch_home, staff.SessionHome):
                row = staff.set_home(row.id, launch_home)
            row = pane_launch.staff_admitted(row)
        return PublishedWorker(row)
    except worker_lifecycle.OperationDeadlineExpired:
        raise
    except (staff.StaffRefused, staff.StaffUnreadable, staff.StaffNotFound, OSError, ValueError) as error:
        raise AdmissionRefused(f"staff: {allowed.name}: {runtime_id}: publication refused: {error}".replace("\n", " ")) from error
