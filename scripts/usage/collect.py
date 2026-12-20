#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Collect model turns and their role histories into an incremental SQLite ledger."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import base64
from bisect import bisect_right
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from itertools import chain
from threading import Event
import fcntl
import json
import hashlib
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, TextIO, Literal, cast, override

if TYPE_CHECKING:
    from scripts.usage.outcomes import ProductionScope

from scripts.lib import unit_runs
from scripts.lib.transcripts import open_transcript, uncompressed_path
from scripts.usage.activity import (
    RequestActivity, RequestEvidence, Waiting, activity_name, claude_atoms, codex_atoms, decode_activity, wait_action,
)
from scripts.usage.agents_log import (
    Assignment, KnownReviewLens as KnownReviewLens, LensNotApplicable as LensNotApplicable,
    ReviewLens as ReviewLens, ReviewLensUnrecorded as ReviewLensUnrecorded, Role, RoleLog, assignments, state_dir,
)
from scripts.usage.rollouts import (
    KnownThreadOpening, ThreadRolloutBuilder, complete_lines as complete_lines, decode_rollout, is_compaction,
    is_edit, parse_timestamp, token_usage,
)


MAC_HOST = "natemccoy@mac"


class LedgerDurability(Enum):
    """Durable production commits or disposable ledgers that need no disk sync."""

    DURABLE = "full"
    DISPOSABLE = "off"

    @override
    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class ClaudeSession:
    machine: str
    agent_id: str


@dataclass(frozen=True)
class ClaudeSubagent:
    machine: str
    parent_id: str
    agent_id: str


@dataclass(frozen=True)
class CodexThread:
    machine: str
    agent_id: str


Agent = ClaudeSession | ClaudeSubagent | CodexThread
Family = Literal["claude", "codex"]
LogFamily = Literal["claude", "codex", "history"]
SourceFamily = Literal["claude", "codex", "history", "checkpoints", "readings", "baseline_readings", "account_roles",
                       "document_jobs"]
LOG_FAMILIES: tuple[LogFamily, ...] = ("claude", "codex", "history")
FILE_NAMED_CODEX_KEYS_VERSION = 8
WORKER_ACCOUNT_ROLES_VERSION = 9
REQUEST_ACTIVITY_VERSION = 10
ATTRIBUTION_INPUTS_VERSION = 11
STORE_VERSION = ATTRIBUTION_INPUTS_VERSION
MAX_SQLITE_INTEGER = (1 << 63) - 1


class SourceState(Enum):
    READY = "ready"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    PARTIAL = "partial"
    SKIPPED = "skipped"
    UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class ReportedEffort:
    value: str


@dataclass(frozen=True)
class EffortNotReported:
    pass


Effort = ReportedEffort | EffortNotReported


@dataclass(frozen=True)
class ReportedModel:
    value: str


@dataclass(frozen=True)
class ModelNotReported:
    pass


Model = ReportedModel | ModelNotReported


@dataclass(frozen=True)
class RecordedAttribution:
    role: Role
    lens: ReviewLens


@dataclass(frozen=True)
class EstimatedAttribution:
    role: Role
    lens: ReviewLens


@dataclass(frozen=True)
class UnassignedAttribution:
    pass


Attribution = RecordedAttribution | EstimatedAttribution | UnassignedAttribution


@dataclass(frozen=True)
class EstimatedDirectorAssignment:
    agent: ClaudeSession | CodexThread
    at: datetime


@dataclass(frozen=True)
class RawTokens:
    input: int
    cache_write_5m: int
    cache_write_1h: int
    cache_read: int
    output: int


@dataclass(frozen=True)
class Turn:
    agent: Agent
    key: str
    at: datetime
    model: Model
    effort: Effort
    tokens: RawTokens
    before_first_edit: bool
    activity: RequestActivity


DocumentJobRole = Literal["designer", "reviewer"]


@dataclass(frozen=True)
class DocumentUsageJob:
    job_id: str
    host: str
    role: DocumentJobRole
    family: Family
    native_id: str
    started_at: datetime

    @property
    def agent(self) -> ClaudeSession | CodexThread:
        if self.family == "claude":
            return ClaudeSession(self.host, self.native_id)
        return CodexThread(self.host, self.native_id)


@dataclass(frozen=True)
class CompleteJobUsage:
    pass


@dataclass(frozen=True)
class UnmeasuredJobInterval:
    since: datetime
    until: datetime


JobUsageCapture = CompleteJobUsage | UnmeasuredJobInterval


class JobUsageOutcome(Enum):
    PENDING = "pending"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"


@dataclass(frozen=True)
class JobUsageTurn:
    key: str
    at: datetime
    model: Model
    effort: Effort
    tokens: RawTokens


@dataclass(frozen=True)
class JobUsageReceipt:
    job: DocumentUsageJob
    outcome: JobUsageOutcome
    capture: JobUsageCapture
    turns: tuple[JobUsageTurn, ...]


@dataclass(frozen=True)
class Compaction:
    agent: Agent
    at: datetime


@dataclass(frozen=True)
class Opening:
    agent: Agent
    at: datetime


@dataclass(frozen=True)
class Edit:
    agent: Agent
    key: str
    at: datetime


@dataclass(frozen=True)
class Folder:
    agent: Agent
    folder: str


@dataclass(frozen=True)
class NoMeasurement:
    pass


ThreadMeasurement = Turn | Compaction | Opening | Edit | Folder
Measurement = ThreadMeasurement | NoMeasurement


@dataclass(frozen=True)
class EventFieldNotCarried:
    pass


HistoryField = str | int | EventFieldNotCarried
HistoryEventType = Literal["run_started", "run_finished", "phase_started", "phase_finished",
                           "pass_started", "pass_finished", "finding_opened", "finding_verdict",
                           "finding_batch_dispatched", "finding_batch_landed", "finding_batch_abandoned"]


@dataclass(frozen=True)
class RunHistoryEvent:
    machine: str
    run_id: str
    event_id: str
    kind: HistoryEventType
    at: datetime
    fields: dict[str, HistoryField]


# Each entry names a stored field, its event field, and its validation rule.
HISTORY_FIELDS: dict[HistoryEventType, tuple[tuple[str, str, Literal["text", "count", "covered"]], ...]] = {
    "run_started": (("plan_doc", "plan_doc", "text"), ("worktree", "worktree", "text")),
    "run_finished": (),
    "phase_started": (("phase_instance_id", "phase_instance_id", "text"),
                      ("phase_id", "phase_id", "text"), ("title", "phase_title", "text")),
    "phase_finished": (("phase_instance_id", "phase_instance_id", "text"), ("state", "status", "text")),
    "pass_started": (("phase_instance_id", "phase_instance_id", "text"),
                     ("pass_instance_id", "pass_instance_id", "text"), ("kind", "pass_kind", "text"),
                     ("task", "called_task", "text"), ("slot", "team_slot", "text"),
                     ("fix_pass", "fix_pass", "count")),
    "pass_finished": (("pass_instance_id", "pass_instance_id", "text"), ("state", "status", "text")),
    "finding_opened": (("phase_instance_id", "phase_instance_id", "text"),
                       ("finding_id", "finding_id", "text"), ("severity", "severity", "text"),
                       ("caught_by", "caught_by", "text"), ("lens", "lens", "text"),
                       ("opened_round", "round", "count")),
    "finding_verdict": (("phase_instance_id", "phase_instance_id", "text"),
                        ("finding_id", "finding_id", "text"), ("state", "resulting_state", "text")),
    "finding_batch_dispatched": (("phase_instance_id", "phase_instance_id", "text"),
                                 ("round", "round", "count"), ("covered", "covered", "covered")),
    "finding_batch_landed": (("phase_instance_id", "phase_instance_id", "text"), ("round", "round", "count")),
    "finding_batch_abandoned": (("phase_instance_id", "phase_instance_id", "text"), ("round", "round", "count")),
}


@dataclass(frozen=True)
class FileCursor:
    offset: int
    context: str | None = None


@dataclass(frozen=True)
class ThreadNotIdentified:
    pass


@dataclass
class CodexContext:
    machine: str
    file_name: str
    agent: CodexThread | ThreadNotIdentified = field(default_factory=ThreadNotIdentified)
    model: Model = field(default_factory=ModelNotReported)
    effort: Effort = field(default_factory=EffortNotReported)
    edit_seen: bool = False
    lifecycle: ThreadRolloutBuilder = field(default_factory=ThreadRolloutBuilder)
    evidence: RequestEvidence = field(default_factory=RequestEvidence)

    def consume(self, line: str, offset: int) -> tuple[ThreadMeasurement, ...]:
        record = decode_rollout(line)
        if record is None:
            return ()
        previous_opening = self.lifecycle.opening
        payload = object_fields(record.get("payload"))
        if record.get("type") == "session_meta":
            # Reuse the opening parser without retaining its usage sample lists.
            self.lifecycle.consume(record)
            thread_id = payload.get("id")
            if isinstance(thread_id, str) and thread_id:
                self.agent = CodexThread(self.machine, thread_id)
        if record.get("type") == "turn_context":
            self.model = reported_model(payload.get("model"))
            self.effort = reported_effort(payload.get("effort"))
        edited = is_edit(record)
        self.edit_seen = self.edit_seen or edited
        # A request's items precede its token count, also in the replayed prefix.
        self.evidence.add(codex_atoms(cast(dict[str, object], cast(object, record))))
        at = parse_timestamp(record.get("timestamp"))
        if not isinstance(self.agent, CodexThread):
            return ()
        values: list[ThreadMeasurement] = []
        if record.get("type") == "session_meta" and isinstance(payload.get("cwd"), str):
            values.append(Folder(self.agent, cast(str, payload["cwd"])))
        opening = self.lifecycle.opening
        if isinstance(opening, KnownThreadOpening) and opening != previous_opening:
            values.append(Opening(self.agent, opening.at))
        if at is None:
            return tuple(values)
        if edited:
            values.append(Edit(self.agent, codex_key(self.file_name, offset), at))
        if is_compaction(record):
            values.append(Compaction(self.agent, at))
        usage = token_usage(record)
        if usage is None:
            return tuple(values)
        activity = self.evidence.result()
        self.evidence = RequestEvidence()
        # Validate the reported input total before its cached portion is removed.
        _ = token_count(usage.uncached_input + usage.cached_input)
        values.append(Turn(self.agent, codex_key(self.file_name, offset), at, self.model, self.effort,
                           RawTokens(token_count(usage.uncached_input), 0, 0,
                                     token_count(usage.cached_input), token_count(usage.output)),
                           not self.edit_seen, activity))
        return tuple(values)


def codex_key(file_name: str, offset: int) -> str:
    return f"{file_name}:{offset}"


def object_fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def json_fields(line: str | bytes) -> dict[str, object]:
    try:
        value = cast(object, json.loads(line))
        return object_fields(value)
    except (ValueError, UnicodeError, RecursionError):
        return {}


def reported_effort(value: object) -> Effort:
    return ReportedEffort(value) if isinstance(value, str) and value else EffortNotReported()


def reported_model(value: object) -> Model:
    return ReportedModel(value) if isinstance(value, str) and value else ModelNotReported()


def token_count(value: object) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        if not 0 <= value <= MAX_SQLITE_INTEGER:
            raise ValueError("token count outside storage range")
        return value
    return 0


def claude_edit(record: dict[str, object]) -> bool:
    content = object_fields(record.get("message")).get("content")
    if record.get("type") != "assistant" or not isinstance(content, list):
        return False
    for value in cast(list[object], content):
        block = object_fields(value)
        if block.get("type") == "tool_use" and block.get("name") in ("Edit", "Write", "NotebookEdit"):
            return True
    return False


def claude_measurement(record: dict[str, object], agent: ClaudeSession | ClaudeSubagent,
                       edit_seen: bool, activity: RequestActivity) -> Measurement:
    at = parse_timestamp(record.get("timestamp"))
    if at is None:
        return NoMeasurement()
    if record.get("type") == "system" and record.get("subtype") == "compact_boundary":
        return Compaction(agent, at)
    message = object_fields(record.get("message"))
    usage_value = message.get("usage")
    message_id = message.get("id")
    if (record.get("type") != "assistant" or not isinstance(usage_value, dict)
            or not isinstance(message_id, str) or not message_id):
        return NoMeasurement()
    usage = cast(dict[str, object], usage_value)
    creation = object_fields(usage.get("cache_creation"))
    five_minute = token_count(creation.get("ephemeral_5m_input_tokens"))
    one_hour = token_count(creation.get("ephemeral_1h_input_tokens"))
    five_minute += max(0, token_count(usage.get("cache_creation_input_tokens")) - five_minute - one_hour)
    key = claude_turn_key(record)
    return Turn(agent, key, at, reported_model(message.get("model")),
                reported_effort(record.get("effort")),
                RawTokens(token_count(usage.get("input_tokens")), five_minute, one_hour,
                          token_count(usage.get("cache_read_input_tokens")),
                          token_count(usage.get("output_tokens"))), not edit_seen, activity)


def document_usage_complete(source: Path, family: Literal["claude", "codex"], measured: set[str]) -> bool:
    if not measured:
        return False
    size = source.stat().st_size
    end = 0
    codex_turn_open = False
    codex_usage = False
    codex_turns = 0
    with source.open("rb") as stream:
        for offset, line in complete_lines(stream):
            end = offset + len(line)
            fields = json_fields(line)
            if not fields:
                return False
            if family == "claude" and fields.get("type") == "assistant":
                try:
                    key = claude_turn_key(fields)
                except ValueError:
                    return False
                if key not in measured:
                    return False
            if family != "codex" or fields.get("type") != "event_msg":
                continue
            event = object_fields(fields.get("payload")).get("type")
            if event == "task_started":
                if codex_turn_open:
                    return False
                codex_turn_open, codex_usage = True, False
            elif codex_turn_open and event == "token_count" and codex_key(source.name, offset) in measured:
                codex_usage = True
            elif event == "task_complete":
                if not codex_turn_open or not codex_usage:
                    return False
                codex_turn_open = False
                codex_turns += 1
            elif event == "turn_aborted":
                return False
    return end == size and (family == "claude" or (codex_turns > 0 and not codex_turn_open))


def claude_turn_key(record: dict[str, object]) -> str:
    message_id = object_fields(record.get("message")).get("id")
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("Claude message id missing")
    return json.dumps((message_id, record.get("requestId")), separators=(",", ":"))


TOKEN_FIELDS = ("input", "cache_write_5m", "cache_write_1h", "cache_read", "output")


def token_values(tokens: RawTokens) -> tuple[int, int, int, int, int]:
    return tokens.input, tokens.cache_write_5m, tokens.cache_write_1h, tokens.cache_read, tokens.output


def job_usage_folder() -> Path:
    return state_dir() / "document-usage"


def job_receipt_name(job_id: str) -> str:
    return hashlib.sha256(job_id.encode()).hexdigest() + ".json"


def receipt_text(fields: dict[str, object], name: str) -> str:
    value = fields.get(name)
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(f"invalid usage receipt {name}")
    return value


def receipt_date(fields: dict[str, object], name: str) -> datetime:
    stamp = datetime.fromisoformat(receipt_text(fields, name))
    if stamp.utcoffset() is None:
        raise ValueError(f"usage receipt {name} needs a UTC offset")
    return stamp.astimezone(timezone.utc)


def receipt_token(fields: dict[str, object], name: str) -> int:
    value = fields.get(name)
    if type(value) is not int or not 0 <= value <= MAX_SQLITE_INTEGER:
        raise ValueError(f"invalid usage receipt {name}")
    return value


def encode_job_usage(receipt: JobUsageReceipt) -> dict[str, object]:
    job = receipt.job
    capture = receipt.capture
    turns = [{"key": turn.key, "at": turn.at.isoformat(),
              "model": turn.model.value if isinstance(turn.model, ReportedModel) else None,
              "effort": turn.effort.value if isinstance(turn.effort, ReportedEffort) else None,
              "tokens": asdict(turn.tokens)} for turn in receipt.turns]
    return {"version": 1, "job_id": job.job_id, "host": job.host, "role": job.role, "family": job.family,
            "native_id": job.native_id, "started_at": job.started_at.isoformat(), "outcome": receipt.outcome.value,
            "capture": ({"state": "unmeasured", "since": capture.since.isoformat(), "until": capture.until.isoformat()}
                        if isinstance(capture, UnmeasuredJobInterval) else {"state": "complete"}),
            "turn_count": len(turns), "turns": turns}


def decode_job_usage(fields: dict[str, object], name: str) -> JobUsageReceipt:
    job_id = receipt_text(fields, "job_id")
    role, family = fields.get("role"), fields.get("family")
    if (receipt_token(fields, "version") != 1 or name != job_receipt_name(job_id)
            or role not in ("designer", "reviewer") or family not in ("claude", "codex")):
        raise ValueError("invalid document usage job identity")
    job = DocumentUsageJob(job_id, receipt_text(fields, "host"), role, family,
                           receipt_text(fields, "native_id"), receipt_date(fields, "started_at"))
    outcome = JobUsageOutcome(receipt_text(fields, "outcome"))
    saved_capture = object_fields(fields.get("capture"))
    capture: JobUsageCapture
    if saved_capture.get("state") == "complete" and outcome is not JobUsageOutcome.PENDING:
        capture = CompleteJobUsage()
    elif saved_capture.get("state") == "unmeasured":
        since, until = receipt_date(saved_capture, "since"), receipt_date(saved_capture, "until")
        if not job.started_at <= since <= until:
            raise ValueError("invalid unmeasured job interval")
        capture = UnmeasuredJobInterval(since, until)
    else:
        raise ValueError("invalid job usage capture state")
    turns = fields.get("turns")
    if not isinstance(turns, list) or receipt_token(fields, "turn_count") != len(cast(list[object], turns)):
        raise ValueError("invalid usage receipt turn count")
    dated: dict[str, JobUsageTurn] = {}
    for value in cast(list[object], turns):
        turn = object_fields(value)
        key, at = receipt_text(turn, "key"), receipt_date(turn, "at")
        if key in dated or at < job.started_at:
            raise ValueError("invalid or repeated job usage turn")
        model, effort = (turn.get(field) for field in ("model", "effort"))
        if any(value is not None and (not isinstance(value, str) or not value.isprintable()) for value in (model, effort)):
            raise ValueError("invalid job usage model or effort")
        tokens = object_fields(turn.get("tokens"))
        counts = RawTokens(*(receipt_token(tokens, field) for field in TOKEN_FIELDS))
        dated[key] = JobUsageTurn(key, at, reported_model(model), reported_effort(effort), counts)
    return JobUsageReceipt(job, outcome, capture, tuple(dated.values()))


def read_job_usage(job_id: str, *, folder: Path | None = None) -> JobUsageReceipt:
    path = (folder if folder is not None else job_usage_folder()) / job_receipt_name(job_id)
    return decode_job_usage(json_fields(path.read_bytes()), path.name)


def merge_job_turn(previous: JobUsageTurn, current: JobUsageTurn, family: Family) -> JobUsageTurn:
    if previous == current:
        return previous
    if family == "codex":
        raise ValueError("conflicting Codex usage for the same job turn")
    counts = RawTokens(*(max(before, after) for before, after in zip(token_values(previous.tokens), token_values(current.tokens))))
    return replace(previous, at=min(previous.at, current.at), tokens=counts)


def merge_job_capture(previous: JobUsageCapture, current: JobUsageCapture, *, new_turns: bool) -> JobUsageCapture:
    if isinstance(previous, CompleteJobUsage):
        return previous
    if isinstance(current, CompleteJobUsage):
        return current if new_turns else previous
    return UnmeasuredJobInterval(min(previous.since, current.since), max(previous.until, current.until))


def write_job_usage(job: DocumentUsageJob, outcome: JobUsageOutcome, capture: JobUsageCapture,
                    measurements: Iterable[Turn], *, folder: Path | None = None) -> JobUsageReceipt:
    """Commit dated usage before the launcher removes the job's native store."""
    from scripts.lib.atomic_file import write_text_atomic

    folder = folder if folder is not None else job_usage_folder()
    name = job_receipt_name(job.job_id)
    path = folder / name
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / f"{name}.lock").open("ab") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        turns: dict[str, JobUsageTurn] = {}
        try:
            previous = read_job_usage(job.job_id, folder=folder)
        except FileNotFoundError:
            previous = None
        else:
            if previous.job != job or (previous.outcome is not JobUsageOutcome.PENDING
                                       and outcome not in (previous.outcome, JobUsageOutcome.PENDING)):
                raise ValueError("job usage conflicts with its saved identity or outcome")
            if previous.outcome is not JobUsageOutcome.PENDING:
                outcome = previous.outcome
            turns.update((turn.key, turn) for turn in previous.turns)
        saved_count = len(turns)
        for turn in measurements:
            if turn.agent != job.agent:
                raise ValueError("usage turn belongs to another native job")
            if turn.at.utcoffset() is None:
                raise ValueError("usage turn date needs a UTC offset")
            current = JobUsageTurn(turn.key, turn.at, turn.model, turn.effort, turn.tokens)
            turns[turn.key] = merge_job_turn(turns[turn.key], current, job.family) if turn.key in turns else current
        if previous is not None:
            capture = merge_job_capture(previous.capture, capture, new_turns=len(turns) > saved_count)
        receipt = JobUsageReceipt(job, outcome, capture, tuple(sorted(turns.values(), key=lambda turn: (turn.at, turn.key))))
        fields = encode_job_usage(receipt)
        validated = decode_job_usage(fields, name)
        write_text_atomic(path, json.dumps(fields, separators=(",", ":")) + "\n", new_file_mode=0o600)
    return validated


SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    machine TEXT NOT NULL, family TEXT NOT NULL, kind TEXT NOT NULL,
    parent_id TEXT NOT NULL, agent_id TEXT NOT NULL, turn_key TEXT NOT NULL,
    at TEXT NOT NULL, model TEXT NOT NULL, effort TEXT,
    input INTEGER NOT NULL, cache_write_5m INTEGER NOT NULL,
    cache_write_1h INTEGER NOT NULL, cache_read INTEGER NOT NULL, output INTEGER NOT NULL,
    before_first_edit INTEGER NOT NULL, role TEXT, lens TEXT,
    attribution TEXT NOT NULL, lens_state TEXT NOT NULL,
    activity TEXT NOT NULL DEFAULT 'unclassified', wait_action TEXT,
    PRIMARY KEY (machine, family, parent_id, agent_id, turn_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS claude_message ON turns (machine, turn_key)
    WHERE family = 'claude';
CREATE INDEX IF NOT EXISTS turns_at ON turns (at);
CREATE INDEX IF NOT EXISTS turns_agent_at ON turns (machine, family, parent_id, agent_id, at);
CREATE INDEX IF NOT EXISTS turns_director_cost ON turns (at, machine, agent_id, model, input, cache_read, cache_write_5m, cache_write_1h, output)
    WHERE role = 'director';
CREATE TABLE IF NOT EXISTS compactions (
    machine TEXT NOT NULL, family TEXT NOT NULL, parent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (machine, family, parent_id, agent_id, at)
);
CREATE TABLE IF NOT EXISTS cursors (
    machine TEXT NOT NULL, path TEXT NOT NULL, offset INTEGER NOT NULL, context TEXT,
    PRIMARY KEY (machine, path)
);
CREATE TABLE IF NOT EXISTS director_starts (
    machine TEXT NOT NULL, path TEXT NOT NULL, family TEXT NOT NULL, agent_id TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (machine, path, family, agent_id)
);
CREATE TABLE IF NOT EXISTS attribution_inputs (
    machine TEXT NOT NULL, family TEXT NOT NULL, parent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, history TEXT NOT NULL,
    PRIMARY KEY (machine, family, parent_id, agent_id)
);
CREATE TABLE IF NOT EXISTS document_usage_jobs (
    job_id TEXT PRIMARY KEY, host TEXT NOT NULL, role TEXT NOT NULL, family TEXT NOT NULL,
    native_id TEXT NOT NULL, started_at TEXT NOT NULL, outcome TEXT NOT NULL,
    capture TEXT NOT NULL, unmeasured_since TEXT, unmeasured_until TEXT
);
CREATE TABLE IF NOT EXISTS document_usage_turns (
    machine TEXT NOT NULL, family TEXT NOT NULL, parent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, turn_key TEXT NOT NULL, job_id TEXT NOT NULL,
    PRIMARY KEY (machine, family, parent_id, agent_id, turn_key)
);
CREATE TABLE IF NOT EXISTS codex_turn_corrections (
    machine TEXT NOT NULL, agent_id TEXT NOT NULL, turn_key TEXT NOT NULL,
    model TEXT NOT NULL, effort TEXT, before_first_edit INTEGER NOT NULL,
    PRIMARY KEY (machine, agent_id, turn_key)
);
CREATE TABLE IF NOT EXISTS producer_usage_starts (
    machine TEXT NOT NULL, family TEXT NOT NULL, agent_id TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (machine, family, agent_id, at)
);
CREATE TABLE IF NOT EXISTS role_log_sources (
    machine TEXT PRIMARY KEY, problems INTEGER NOT NULL, state TEXT NOT NULL, read_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turn_sources (
    machine TEXT NOT NULL, family TEXT NOT NULL, state TEXT NOT NULL,
    read_at TEXT NOT NULL, last_complete_at TEXT,
    PRIMARY KEY (machine, family)
);
CREATE TABLE IF NOT EXISTS openings (
    machine TEXT NOT NULL, family TEXT NOT NULL, parent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (machine, family, parent_id, agent_id)
);
CREATE TABLE IF NOT EXISTS folders (
    machine TEXT NOT NULL, family TEXT NOT NULL, parent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, folder TEXT NOT NULL,
    PRIMARY KEY (machine, family, parent_id, agent_id)
);
CREATE TABLE IF NOT EXISTS edits (
    machine TEXT NOT NULL, family TEXT NOT NULL, parent_id TEXT NOT NULL,
    agent_id TEXT NOT NULL, edit_key TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (machine, family, parent_id, agent_id, edit_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS claude_edit_message ON edits (machine, edit_key)
    WHERE family = 'claude';
CREATE TABLE IF NOT EXISTS runs (
    machine TEXT NOT NULL, run_id TEXT NOT NULL, started_at TEXT NOT NULL,
    plan_doc TEXT, worktree TEXT, finished_at TEXT, source_event TEXT NOT NULL,
    PRIMARY KEY (machine, run_id)
);
CREATE TABLE IF NOT EXISTS phases (
    machine TEXT NOT NULL, run_id TEXT NOT NULL, phase_instance_id TEXT NOT NULL,
    phase_id TEXT, title TEXT, started_at TEXT NOT NULL, state TEXT, finished_at TEXT,
    source_event TEXT NOT NULL, PRIMARY KEY (machine, phase_instance_id)
);
CREATE TABLE IF NOT EXISTS passes (
    machine TEXT NOT NULL, run_id TEXT NOT NULL, phase_instance_id TEXT, pass_instance_id TEXT NOT NULL,
    kind TEXT, task TEXT, slot TEXT, fix_pass INTEGER, started_at TEXT NOT NULL,
    state TEXT, finished_at TEXT, source_event TEXT NOT NULL, PRIMARY KEY (machine, pass_instance_id)
);
CREATE TABLE IF NOT EXISTS findings (
    machine TEXT NOT NULL, run_id TEXT NOT NULL, phase_instance_id TEXT NOT NULL, finding_id TEXT NOT NULL,
    severity TEXT, caught_by TEXT, lens TEXT, opened_round INTEGER, opened_at TEXT NOT NULL,
    state TEXT, state_at TEXT NOT NULL, source_event TEXT NOT NULL,
    PRIMARY KEY (machine, phase_instance_id, finding_id)
);
CREATE TABLE IF NOT EXISTS repair_rounds (
    machine TEXT NOT NULL, run_id TEXT NOT NULL, phase_instance_id TEXT NOT NULL, round INTEGER NOT NULL,
    dispatched_at TEXT NOT NULL, covered INTEGER, state TEXT NOT NULL, state_at TEXT NOT NULL,
    source_event TEXT NOT NULL, PRIMARY KEY (machine, phase_instance_id, round)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    commit_id TEXT PRIMARY KEY, at TEXT NOT NULL, plan_slug TEXT, phase_id TEXT,
    mapping TEXT NOT NULL, machine TEXT, run_id TEXT, phase_instance_id TEXT
);
CREATE TABLE IF NOT EXISTS account_readings (
    machine TEXT NOT NULL, account TEXT NOT NULL, at TEXT NOT NULL,
    remaining_state TEXT NOT NULL, remaining REAL, credits_state TEXT NOT NULL, credits REAL,
    PRIMARY KEY (machine, account, at)
);
CREATE TABLE IF NOT EXISTS account_role_changes (
    machine TEXT NOT NULL, at TEXT NOT NULL, role TEXT NOT NULL, label TEXT NOT NULL,
    PRIMARY KEY (machine, at, role, label)
);
"""


class StorePredatesFileNamedCodexKeys(Exception):
    def __init__(self, version: int) -> None:
        super().__init__(f"store version {version} predates file-named Codex keys")
        self.version: int = version


def check_store_key_version(db: sqlite3.Connection) -> int:
    version = cast(int, db.execute("PRAGMA user_version").fetchone()[0])
    if 0 < version < FILE_NAMED_CODEX_KEYS_VERSION:
        raise StorePredatesFileNamedCodexKeys(version)
    return version


# Columns added after the first stored version, in table order.
ADDED_TURN_COLUMNS = (("activity", "TEXT NOT NULL DEFAULT 'unclassified'"), ("wait_action", "TEXT"))


def migrate_store(db: sqlite3.Connection) -> None:
    version = check_store_key_version(db)
    with db:
        columns = {cast(str, row[1]) for row in cast(Iterable[sqlite3.Row],
                                                    db.execute("PRAGMA table_info(cursors)"))}
        if "context" not in columns:
            _ = db.execute("ALTER TABLE cursors ADD COLUMN context TEXT")
    if version < STORE_VERSION:
        with db:
            if version < REQUEST_ACTIVITY_VERSION:
                present = {cast(str, row[1]) for row in cast(Iterable[sqlite3.Row],
                                                             db.execute("PRAGMA table_info(turns)"))}
                for name, definition in ADDED_TURN_COLUMNS:
                    if name not in present:
                        _ = db.execute(f"ALTER TABLE turns ADD COLUMN {name} {definition}")
                _ = db.execute("DELETE FROM cursors")
            if version < WORKER_ACCOUNT_ROLES_VERSION:
                _ = db.execute("""
                    INSERT OR IGNORE INTO account_role_changes (machine, at, role, label)
                    SELECT machine, at, 'workers', label FROM account_role_changes WHERE role = 'seats'
                """)
                _ = db.execute("DELETE FROM account_role_changes WHERE role = 'seats'")
            if version < ATTRIBUTION_INPUTS_VERSION:
                _ = db.execute("""
                    INSERT OR IGNORE INTO attribution_inputs
                    SELECT DISTINCT machine, family, parent_id, agent_id, '' FROM turns
                """)
            _ = db.execute(f"PRAGMA user_version = {STORE_VERSION}")


def identity_columns(agent: Agent) -> tuple[str, str, str, str, str]:
    if isinstance(agent, ClaudeSubagent):
        return agent.machine, "claude", "subagent", agent.parent_id, agent.agent_id
    if isinstance(agent, ClaudeSession):
        return agent.machine, "claude", "session", "", agent.agent_id
    return agent.machine, "codex", "thread", "", agent.agent_id


def stored_identity(row: sqlite3.Row) -> Agent:
    machine = cast(str, row["machine"])
    agent_id = cast(str, row["agent_id"])
    if row["family"] == "codex":
        return CodexThread(machine, agent_id)
    if row["kind"] == "subagent":
        return ClaudeSubagent(machine, cast(str, row["parent_id"]), agent_id)
    return ClaudeSession(machine, agent_id)


def attribution_columns(value: Attribution) -> tuple[str | None, str | None, str, str]:
    if isinstance(value, UnassignedAttribution):
        return None, None, "unassigned", "not_applicable"
    state = "recorded" if isinstance(value, RecordedAttribution) else "estimated"
    if isinstance(value.lens, KnownReviewLens):
        return value.role, value.lens.value, state, "known"
    lens_state = "unrecorded" if isinstance(value.lens, ReviewLensUnrecorded) else "not_applicable"
    return value.role, None, state, lens_state


@dataclass
class RoleResolver:
    log: RoleLog
    sessions: set[str]
    directors: dict[Agent, tuple[Assignment, ...]] = field(default_factory=dict)
    worker_ids: set[str] = field(default_factory=set)
    histories: dict[Agent, tuple[Assignment, ...]] = field(default_factory=dict)
    producers: dict[Agent, tuple[Assignment, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        candidates: dict[str, set[str]] = {}
        for agent_id in self.sessions:
            candidates.setdefault(agent_id[:8], set()).add(agent_id)
        for prefix, history in self.log.assignments.items():
            if (re.fullmatch(r"[0-9a-fA-F]{8}", prefix)
                    and any(entry.role == "worker" for entry in history)):
                matches = candidates.get(prefix, set())
                if len(matches) == 1:
                    self.worker_ids.update(matches)

    def signature(self, agent: Agent) -> str:
        agent_id = agent.agent_id
        history = (*self.log.assignments.get(agent_id, ()),
                   *(self.log.assignments.get(agent_id[:8], ())
                     if isinstance(agent, ClaudeSession) and agent_id in self.worker_ids else ()),
                   *self.directors.get(agent, ()), *self.producers.get(agent, ()))
        return hashlib.sha256(repr(history).encode()).hexdigest()

    def register_turn(self, db: sqlite3.Connection, agent: Agent) -> None:
        machine, family, _, parent_id, agent_id = identity_columns(agent)
        _ = db.execute("INSERT OR IGNORE INTO attribution_inputs VALUES (?, ?, ?, ?, ?)",
                       (machine, family, parent_id, agent_id, self.signature(agent)))

    def resolve(self, agent: Agent, at: datetime) -> Attribution:
        if agent not in self.histories:
            history = self.log.assignments.get(agent.agent_id, ())
            if isinstance(agent, ClaudeSession) and agent.agent_id in self.worker_ids:
                history += self.log.assignments.get(agent.agent_id[:8], ())
            history += self.producers.get(agent, ())
            self.histories[agent] = tuple(sorted(history, key=lambda entry: entry.at))
        history = self.histories[agent]
        index = bisect_right(history, at, key=lambda entry: entry.at)
        assignment = history[index - 1] if index else None
        # A run event names its director explicitly, independently of cwd.
        evidence = [entry for entry in self.directors.get(agent, ()) if entry.at <= at]
        if evidence:
            director = max(evidence, key=lambda entry: entry.at)
            if (not isinstance(assignment, Assignment)
                    or assignment.role == "interactive" and director.at >= assignment.at):
                assignment = director
        if not isinstance(assignment, Assignment):
            return UnassignedAttribution()
        lens = assignment.review_lens
        report_lens = (LensNotApplicable() if assignment.role != "review" else
                       lens if isinstance(lens, KnownReviewLens) else ReviewLensUnrecorded())
        return (EstimatedAttribution(assignment.role, report_lens) if assignment.approximate
                else RecordedAttribution(assignment.role, report_lens))


def save_measurement(db: sqlite3.Connection, value: Measurement, resolver: RoleResolver) -> int:
    if isinstance(value, NoMeasurement):
        return 0
    machine, family, kind, parent_id, agent_id = identity_columns(value.agent)
    if isinstance(value, Folder):
        _ = db.execute("INSERT INTO folders VALUES (?, ?, ?, ?, ?) " +
                       "ON CONFLICT(machine, family, parent_id, agent_id) DO UPDATE SET folder = excluded.folder " +
                       "WHERE folders.family = 'codex' AND folders.folder != excluded.folder",
                       (machine, family, parent_id, agent_id, value.folder))
        return 0
    if isinstance(value, Opening):
        # Codex metadata can revise its opening; Claude keeps its first timestamp.
        _ = db.execute("INSERT INTO openings VALUES (?, ?, ?, ?, ?) " +
                       "ON CONFLICT(machine, family, parent_id, agent_id) DO UPDATE SET at = excluded.at " +
                       "WHERE openings.family = 'codex' AND openings.at != excluded.at",
                       (machine, family, parent_id, agent_id, value.at.isoformat()))
        return 0
    if isinstance(value, Edit):
        _ = db.execute("INSERT OR IGNORE INTO edits VALUES (?, ?, ?, ?, ?, ?)",
                       (machine, family, parent_id, agent_id, value.key, value.at.isoformat()))
        return 0
    if isinstance(value, Compaction):
        _ = db.execute("INSERT OR IGNORE INTO compactions VALUES (?, ?, ?, ?, ?)",
                       (machine, family, parent_id, agent_id, value.at.isoformat()))
        return 0
    tokens = value.tokens
    model = value.model.value if isinstance(value.model, ReportedModel) else "unreported"
    effort = value.effort.value if isinstance(value.effort, ReportedEffort) else None
    activity, action = activity_name(value.activity), wait_action(value.activity)
    result = db.execute("INSERT OR IGNORE INTO turns VALUES (" + ",".join("?" for _ in range(21)) + ")",
                        (machine, family, kind, parent_id, agent_id, value.key, value.at.isoformat(),
                         model, effort, tokens.input, tokens.cache_write_5m, tokens.cache_write_1h,
                         tokens.cache_read, tokens.output, int(value.before_first_edit),
                         *attribution_columns(resolver.resolve(value.agent, value.at)), activity, action))
    if result.rowcount:
        resolver.register_turn(db, value.agent)
    if result.rowcount == 0 and family == "claude":
        # A later line of the message has seen at least the earlier lines' blocks.
        _ = db.execute("UPDATE turns SET input = MAX(input, ?), " +
                       "cache_write_5m = MAX(cache_write_5m, ?), " +
                       "cache_write_1h = MAX(cache_write_1h, ?), " +
                       "cache_read = MAX(cache_read, ?), output = MAX(output, ?), " +
                       "before_first_edit = MIN(before_first_edit, ?), activity = ?, wait_action = ? " +
                       "WHERE machine = ? AND family = 'claude' AND turn_key = ?",
                       (tokens.input, tokens.cache_write_5m, tokens.cache_write_1h,
                        tokens.cache_read, tokens.output, int(value.before_first_edit),
                        activity, action, machine, value.key))
    elif result.rowcount == 0:
        # A re-read request sets its activity without counting as added.
        key = (machine, family, parent_id, agent_id, value.key)
        _ = db.execute("UPDATE turns SET activity = ?, wait_action = ? " +
                       "WHERE machine = ? AND family = ? AND parent_id = ? AND agent_id = ? AND turn_key = ? " +
                       "AND (activity IS NOT ? OR wait_action IS NOT ?)",
                       (activity, action, *key, activity, action))
        # The receipt supplies the counts. The transcript supplies the native metadata.
        native_flags = (model, effort, int(value.before_first_edit))
        updated = db.execute("""
            UPDATE turns AS t SET model = ?, effort = ?, before_first_edit = ?
            WHERE (t.machine, t.family, t.parent_id, t.agent_id, t.turn_key) = (?, ?, ?, ?, ?)
              AND EXISTS (SELECT 1 FROM document_usage_turns AS j
                          WHERE (j.machine, j.family, j.parent_id, j.agent_id, j.turn_key)
                              = (t.machine, t.family, t.parent_id, t.agent_id, t.turn_key))
            """, (*native_flags, *key))
        if not updated.rowcount:
            # Keep corrections available for a later job receipt.
            _ = db.execute("""
                INSERT INTO codex_turn_corrections
                SELECT t.machine, t.agent_id, t.turn_key, ?, ?, ? FROM turns AS t
                WHERE (t.machine, t.family, t.parent_id, t.agent_id, t.turn_key) = (?, ?, ?, ?, ?)
                  AND ((t.model, t.effort, t.before_first_edit) IS NOT (?, ?, ?)
                       OR EXISTS (SELECT 1 FROM codex_turn_corrections AS c
                                  WHERE (c.machine, c.agent_id, c.turn_key) = (t.machine, t.agent_id, t.turn_key)))
                ON CONFLICT(machine, agent_id, turn_key) DO UPDATE SET
                    model = excluded.model, effort = excluded.effort, before_first_edit = excluded.before_first_edit
                """, (*native_flags, *key, *native_flags))
    return result.rowcount


def save_job_usage(db: sqlite3.Connection, machine: str, receipt: JobUsageReceipt,
                   resolver: RoleResolver | None = None) -> int:
    job = receipt.job
    _, family, kind, parent_id, agent_id = identity_columns(job.agent)
    if job.host != machine:
        raise ValueError("document usage receipt belongs to another host")
    identity = (machine, job.role, family, agent_id, job.started_at.isoformat())
    outcome = receipt.outcome.value
    capture = receipt.capture
    added = 0
    new_turns = False
    with db:
        previous = cast(sqlite3.Row | None, db.execute(
            "SELECT host, role, family, native_id, started_at, outcome, capture, unmeasured_since, unmeasured_until "
            + "FROM document_usage_jobs WHERE job_id = ?", (job.job_id,)).fetchone())
        if previous is not None:
            if tuple(previous)[:5] != identity or (previous[5] != "pending" and outcome not in (previous[5], "pending")):
                raise ValueError("document usage job conflicts with its ledger identity or outcome")
            if previous[5] != "pending":
                outcome = cast(str, previous[5])
        for turn in receipt.turns:
            key = (machine, family, parent_id, agent_id, turn.key)
            tokens = turn.tokens
            counts = token_values(tokens)
            inserted = db.execute("INSERT OR IGNORE INTO turns VALUES (" + ",".join("?" * 21) + ")",
                                  (machine, family, kind, parent_id, agent_id, turn.key, turn.at.isoformat(),
                                   turn.model.value if isinstance(turn.model, ReportedModel) else "unreported",
                                   turn.effort.value if isinstance(turn.effort, ReportedEffort) else None,
                                   *counts, 1, job.role, None, "recorded", "not_applicable", "unclassified", None))
            if inserted.rowcount:
                # Standalone receipts carry a fixed role without a role log.
                (resolver or RoleResolver(RoleLog({}, ()), set())).register_turn(db, job.agent)
            native = None
            if not inserted.rowcount:
                # Claude can share a request across native sessions on the same host.
                scope = ("machine = ? AND family = ? AND turn_key = ?" if family == "claude" else
                         "(machine, family, parent_id, agent_id, turn_key) = (?, ?, ?, ?, ?)")
                lookup = (machine, family, turn.key) if family == "claude" else key
                native = cast(sqlite3.Row | None, db.execute(
                    "SELECT parent_id, agent_id, at, input, cache_write_5m, cache_write_1h, cache_read, output "
                    + "FROM turns WHERE " + scope, lookup).fetchone())
                if native is None:
                    raise ValueError("document usage turn is missing from the ledger")
                native_parent, native_agent = cast(tuple[str, str], tuple(native)[:2])
                key = (machine, family, native_parent, native_agent, turn.key)
            link = db.execute("INSERT OR IGNORE INTO document_usage_turns VALUES (?, ?, ?, ?, ?, ?)",
                              (*key, job.job_id))
            new_turns = new_turns or bool(link.rowcount)
            if not link.rowcount:
                saved_job = cast(sqlite3.Row, db.execute("SELECT job_id FROM document_usage_turns "
                                 + "WHERE (machine, family, parent_id, agent_id, turn_key) = (?, ?, ?, ?, ?)",
                                 key).fetchone())
                if saved_job[0] != job.job_id:
                    raise ValueError("native usage turn belongs to another document job")
            if native is not None:
                # Codex receipts supply the counts for their recorded turns.
                if family == "codex" and not link.rowcount and tuple(native)[2:] != (turn.at.isoformat(), *counts):
                    raise ValueError("document usage turn conflicts with a saved receipt")
                merge_columns = ", ".join(f"{name} = MAX({name}, ?)" for name in TOKEN_FIELDS)
                if family == "codex":
                    merge_columns = ", ".join(f"{name} = ?" for name in TOKEN_FIELDS)
                at = "?" if family == "codex" else "MIN(at, ?)"
                _ = db.execute(f"UPDATE turns SET {merge_columns}, at = {at}, role = ?, lens = NULL, "
                               + "attribution = 'recorded', lens_state = 'not_applicable' "
                               + "WHERE (machine, family, parent_id, agent_id, turn_key) = (?, ?, ?, ?, ?)",
                               (*counts, turn.at.isoformat(), job.role, *key))
                if family == "codex" and link.rowcount:
                    _ = db.execute("""
                        UPDATE turns AS t
                        SET model = c.model, effort = c.effort, before_first_edit = c.before_first_edit
                        FROM codex_turn_corrections AS c
                        WHERE (t.machine, t.family, t.parent_id, t.agent_id, t.turn_key) = (?, ?, ?, ?, ?)
                          AND (c.machine, c.agent_id, c.turn_key) = (t.machine, t.agent_id, t.turn_key)
                        """, key)
                    _ = db.execute("DELETE FROM codex_turn_corrections WHERE (machine, agent_id, turn_key) = (?, ?, ?)",
                                   (machine, agent_id, turn.key))
            added += inserted.rowcount
        if previous is not None:
            saved_capture = (CompleteJobUsage() if previous[6] == "complete" else
                             UnmeasuredJobInterval(datetime.fromisoformat(cast(str, previous[7])),
                                                   datetime.fromisoformat(cast(str, previous[8]))))
            capture = merge_job_capture(saved_capture, capture, new_turns=new_turns)
        state = "unmeasured" if isinstance(capture, UnmeasuredJobInterval) else "complete"
        since = capture.since.isoformat() if isinstance(capture, UnmeasuredJobInterval) else None
        until = capture.until.isoformat() if isinstance(capture, UnmeasuredJobInterval) else None
        _ = db.execute("INSERT INTO document_usage_jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                       + "ON CONFLICT(job_id) DO UPDATE SET outcome = excluded.outcome, capture = excluded.capture, "
                       + "unmeasured_since = excluded.unmeasured_since, unmeasured_until = excluded.unmeasured_until",
                       (job.job_id, *identity, outcome, state, since, until))
    return added


def reattribute(db: sqlite3.Connection, machine: str, resolver: RoleResolver) -> None:
    agents = db.execute("SELECT family, parent_id, agent_id, history FROM attribution_inputs WHERE machine = ?", (machine,))
    for agent_row in cast(Iterable[sqlite3.Row], agents):
        family, parent_id, agent_id, saved = cast(tuple[str, str, str, str], tuple(agent_row))
        agent = (CodexThread(machine, agent_id) if family == "codex" else
                 ClaudeSubagent(machine, parent_id, agent_id) if parent_id else
                 ClaudeSession(machine, agent_id))
        signature = resolver.signature(agent)
        key = (machine, family, parent_id, agent_id)
        if saved == signature:
            continue
        rows = db.execute("SELECT machine, family, kind, parent_id, agent_id, turn_key, at, " +
                          "role, lens, attribution, lens_state FROM turns t " +
                          "WHERE machine = ? AND family = ? AND parent_id = ? AND agent_id = ? " +
                          "AND NOT EXISTS (SELECT 1 FROM document_usage_turns j " +
                          "WHERE (j.machine, j.family, j.parent_id, j.agent_id, j.turn_key) " +
                          "= (t.machine, t.family, t.parent_id, t.agent_id, t.turn_key))", key)
        for row in cast(Iterable[sqlite3.Row], rows):
            at = parse_timestamp(cast(str, row["at"]))
            if at is None:
                continue
            columns = attribution_columns(resolver.resolve(agent, at))
            if columns != (row["role"], row["lens"], row["attribution"], row["lens_state"]):
                _ = db.execute("UPDATE turns SET role = ?, lens = ?, attribution = ?, lens_state = ? " +
                               "WHERE machine = ? AND family = ? AND parent_id = ? AND agent_id = ? AND turn_key = ?",
                               (*columns, *key, row["turn_key"]))
        _ = db.execute("UPDATE attribution_inputs SET history = ? WHERE machine = ? AND family = ? " +
                       "AND parent_id = ? AND agent_id = ?", (signature, *key))


def cursor_at(db: sqlite3.Connection, machine: str, path: str) -> int:
    value = cast(object, db.execute("SELECT offset FROM cursors WHERE machine = ? AND path = ?",
                                    (machine, path)).fetchone())
    return cast(int, cast(sqlite3.Row, value)[0]) if value is not None else 0


def claude_identity(machine: str, path: Path) -> ClaudeSession | ClaudeSubagent:
    path = uncompressed_path(path)
    if path.parent.name == "subagents":
        return ClaudeSubagent(machine, path.parent.parent.name, path.stem.removeprefix("agent-"))
    return ClaudeSession(machine, path.stem)


def evidence_fields(evidence: RequestEvidence) -> dict[str, object]:
    return {"worked": evidence.worked, "wait": wait_action(evidence.first_wait) if evidence.first_wait else None,
            "status": evidence.posted_status}


def saved_evidence(value: object) -> RequestEvidence:
    fields = object_fields(value)
    action = fields.get("wait")
    return RequestEvidence(bool(fields.get("worked")),
                           Waiting(action) if isinstance(action, str) and action else None,
                           bool(fields.get("status")))


def codex_source_identity(value: object) -> str | None:
    if isinstance(value, list):
        fields = cast(list[object], value)
        if len(fields) == 2 and all(isinstance(field, int) for field in fields):
            return f"{fields[0]}:{fields[1]}"
    return None


def codex_opening_digest(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest() if line else ""


@dataclass(frozen=True)
class CodexSourceName:
    basename: str
    opening_digest: str


def codex_source_names(path: Path, context: dict[str, object]) -> dict[str, CodexSourceName]:
    names: dict[str, CodexSourceName] = {}
    for identity, value in object_fields(context.get("prior_codex_names")).items():
        fields = object_fields(value)
        basename, digest = fields.get("basename"), fields.get("opening_digest")
        if isinstance(basename, str) and isinstance(digest, str) and digest:
            names[identity] = CodexSourceName(basename, digest)
    identity = codex_source_identity(context.get("identity"))
    digest = context.get("codex_opening_digest")
    if identity is not None and isinstance(digest, str) and digest:
        name = context.get("codex_name")
        names[identity] = CodexSourceName(name if isinstance(name, str) else uncompressed_path(path).name, digest)
    return names


def read_file(machine: str, path: Path, family: Family,
              previous: int, saved: str | None = None, *,
              codex_name: str | None = None) -> Iterator[ThreadMeasurement | FileCursor]:
    """Read new complete lines with the context stored at the last committed offset."""
    stat = path.stat()
    held = json_fields(saved) if saved else {}
    identity = [stat.st_dev, stat.st_ino]
    prior_codex_names = codex_source_names(path, held) if codex_name is not None else {}
    resumed = (held.get("parser") is True and held.get("identity") == identity and stat.st_size >= previous
               and stat.st_size >= cast(int, held.get("size", 0)))
    if path.suffix == ".zst" and held.get("identity") == identity:
        resumed = True
    saved_opening = held.get("codex_opening_digest")
    if codex_name is not None and not isinstance(saved_opening, str):
        resumed = False
    if resumed and held.get("size") == stat.st_size:
        if held.get("mtime") == stat.st_mtime_ns and held.get("ctime") == stat.st_ctime_ns:
            return
        resumed = False
    if saved and not resumed or previous > stat.st_size:
        previous = 0
    if not saved and previous == stat.st_size:
        return
    context = CodexContext(machine, codex_name if codex_name is not None else uncompressed_path(path).name)
    agent = claude_identity(machine, path)
    edit_seen = False
    # One Claude message spans a line per content block; user lines between them keep it open.
    message_key = ""
    evidence = RequestEvidence()
    opening_seen = False
    folder_seen = False
    completed = 0
    opening_digest = saved_opening if resumed and isinstance(saved_opening, str) else ""
    if resumed:
        context.agent = (CodexThread(machine, cast(str, held["agent"]))
                         if held.get("agent") else ThreadNotIdentified())
        context.model = reported_model(held.get("model"))
        context.effort = reported_effort(held.get("effort"))
        context.edit_seen = bool(held.get("codex_edit"))
        opening = parse_timestamp(held.get("opening"))
        if opening is not None:
            context.lifecycle.opening = KnownThreadOpening(opening)
        edit_seen = bool(held.get("edit"))
        opening_seen = bool(held.get("opening_seen"))
        folder_seen = bool(held.get("folder_seen"))
        message_key = cast(str, held.get("message_key", ""))
        evidence = saved_evidence(held.get("evidence"))
        context.evidence = saved_evidence(held.get("codex_evidence"))
        completed = previous
    with open_transcript(path) as source:
        if resumed:
            _ = source.seek(previous)
        for offset, line in complete_lines(source):
            values: list[ThreadMeasurement] = []
            try:
                if family == "claude":
                    record = json_fields(line)
                    cwd = record.get("cwd")
                    if not folder_seen and isinstance(cwd, str):
                        values.append(Folder(agent, cwd))
                        folder_seen = True
                    edited = claude_edit(record)
                    edit_seen = edit_seen or edited
                    message_id = object_fields(record.get("message")).get("id")
                    if record.get("type") == "assistant" and isinstance(message_id, str) and message_id:
                        key = claude_turn_key(record)
                        if key != message_key:
                            message_key, evidence = key, RequestEvidence()
                        evidence.add(claude_atoms(record))
                    at = parse_timestamp(record.get("timestamp"))
                    if at is not None:
                        if not opening_seen:
                            values.append(Opening(agent, at))
                            opening_seen = True
                        if edited:
                            values.append(Edit(agent, claude_turn_key(record), at))
                    value = (claude_measurement(record, agent, edit_seen, evidence.result())
                             if offset >= previous else NoMeasurement())
                    if not isinstance(value, NoMeasurement):
                        values.append(value)
                else:
                    if codex_name is not None and offset == 0:
                        opening_digest = codex_opening_digest(line)
                    values.extend(context.consume(line.decode("utf-8"), offset))
            except (ValueError, UnicodeError, RecursionError):
                pass
            if offset >= previous:
                yield from values
            completed = offset + len(line)
    next_context: dict[str, object] = {
        "parser": True, "identity": identity, "size": stat.st_size, "mtime": stat.st_mtime_ns, "ctime": stat.st_ctime_ns,
        "agent": context.agent.agent_id if isinstance(context.agent, CodexThread) else None,
        "model": context.model.value if isinstance(context.model, ReportedModel) else None,
        "effort": context.effort.value if isinstance(context.effort, ReportedEffort) else None,
        "codex_edit": context.edit_seen,
        "opening": (context.lifecycle.opening.at.isoformat()
                    if isinstance(context.lifecycle.opening, KnownThreadOpening) else None),
        "edit": edit_seen, "opening_seen": opening_seen, "folder_seen": folder_seen,
        "message_key": message_key, "evidence": evidence_fields(evidence),
        "codex_evidence": evidence_fields(context.evidence),
    }
    if codex_name is not None:
        # A surviving link can still use the name of a file that this path replaced.
        _ = prior_codex_names.pop(f"{stat.st_dev}:{stat.st_ino}", None)
        next_context.update(codex_name=context.file_name, codex_opening_digest=opening_digest,
                            prior_codex_names={identity: asdict(name) for identity, name in prior_codex_names.items()})
    yield FileCursor(completed, json.dumps(next_context, separators=(",", ":")))


def save_cursor(db: sqlite3.Connection, machine: str, path: str, cursor: FileCursor) -> None:
    _ = db.execute("INSERT INTO cursors (machine, path, offset, context) VALUES (?, ?, ?, ?) " +
                   "ON CONFLICT(machine, path) DO UPDATE SET offset = excluded.offset, context = excluded.context",
                   (machine, path, cursor.offset, cursor.context))


def collect_file(db: sqlite3.Connection, machine: str, path: str, local_path: Path,
                 family: Family, resolver: RoleResolver, *, codex_name: str | None = None) -> int:
    added = 0
    with db:
        saved = cast(sqlite3.Row | None, db.execute(
            "SELECT offset, context FROM cursors WHERE machine = ? AND path = ?", (machine, path)).fetchone())
        previous = cast(int, saved[0]) if saved is not None else 0
        context = cast(str | None, saved[1]) if saved is not None else None
        for value in read_file(machine, local_path, family, previous, context, codex_name=codex_name):
            if isinstance(value, FileCursor):
                save_cursor(db, machine, path, value)
            else:
                added += save_measurement(db, value, resolver)
    return added


def known_sessions(db: sqlite3.Connection, machine: str, paths: Iterable[Path]) -> set[str]:
    sessions = {uncompressed_path(path).stem for path in paths if path.parent.name != "subagents"}
    rows = db.execute("SELECT agent_id FROM attribution_inputs " +
                      "WHERE machine = ? AND family = 'claude' AND parent_id = ''", (machine,))
    sessions.update(cast(str, row[0]) for row in cast(Iterable[sqlite3.Row], rows))
    return sessions


def history_root() -> Path:
    return unit_runs.history_root()


def validate_history_fields(kind: HistoryEventType, fields: dict[str, HistoryField]) -> None:
    required = [name for name in ("phase_instance_id", "pass_instance_id", "finding_id", "round")
                if name in fields]
    if kind == "pass_started":
        required.remove("phase_instance_id")
    for name in required:
        value = fields[name]
        if isinstance(value, EventFieldNotCarried) or value == "":
            raise ValueError(f"history {name} missing")
    if kind in ("phase_finished", "pass_finished"):
        state = fields["state"]
        if state == "open":
            raise ValueError("finished history event has open status")


@dataclass(frozen=True)
class HistoryEventNotKept:
    pass


def history_event(record: dict[str, object], machine: str, run_id: str) -> RunHistoryEvent | HistoryEventNotKept:
    kind_value = record.get("event_type")
    event_id = record.get("event_id")
    at = parse_timestamp(record.get("timestamp"))
    if (not isinstance(kind_value, str) or kind_value not in HISTORY_FIELDS
            or not isinstance(event_id, str) or not event_id or at is None):
        return HistoryEventNotKept()
    kind = kind_value
    fields: dict[str, HistoryField] = {}
    try:
        for name, source, rule in HISTORY_FIELDS[kind]:
            value = record.get(source)
            if value is None:
                fields[name] = EventFieldNotCarried()
            elif rule == "text" and isinstance(value, str):
                fields[name] = value
            elif rule == "count" and isinstance(value, int) and not isinstance(value, bool):
                fields[name] = token_count(value)
            elif rule == "covered" and isinstance(value, list):
                covered = cast(list[object], value)
                if not all(isinstance(item, str) for item in covered):
                    raise ValueError("invalid covered finding ids")
                fields[name] = token_count(len(covered))
            else:
                raise ValueError(f"invalid history {source}")
        validate_history_fields(kind, fields)
    except ValueError:
        return HistoryEventNotKept()
    return RunHistoryEvent(machine, run_id, event_id, kind, at, fields)


def read_history_file(machine: str, path: Path, previous: int) -> Iterator[RunHistoryEvent | FileCursor]:
    size = path.stat().st_size
    if size == previous:
        return
    if size < previous:
        previous = 0
    completed = previous
    with path.open("rb") as source:
        _ = source.seek(previous)
        for offset, line in complete_lines(source):
            event = history_event(json_fields(line), machine, path.stem)
            if isinstance(event, RunHistoryEvent):
                yield event
            completed = offset + len(line)
    yield FileCursor(completed)


def history_column(event: RunHistoryEvent, name: str) -> str | int | None:
    value = event.fields[name]
    return None if isinstance(value, EventFieldNotCarried) else value


def save_history_event(db: sqlite3.Connection, event: RunHistoryEvent) -> int:
    kind = event.kind
    machine, run_id, at = event.machine, event.run_id, event.at.isoformat()
    fields = event.fields
    values = {name: history_column(event, name) for name in fields}
    if kind == "run_started":
        row = db.execute("INSERT OR IGNORE INTO runs " +
                         "(machine, run_id, started_at, plan_doc, worktree, source_event) VALUES (?, ?, ?, ?, ?, ?)",
                         (machine, run_id, at, values["plan_doc"], values["worktree"], event.event_id))
    elif kind == "phase_started":
        row = db.execute("INSERT OR IGNORE INTO phases VALUES (?, ?, ?, ?, ?, ?, 'open', NULL, ?)",
                         (machine, run_id, values["phase_instance_id"], values["phase_id"], values["title"], at, event.event_id))
    elif kind == "pass_started":
        row = db.execute("INSERT OR IGNORE INTO passes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', NULL, ?)",
                         (machine, run_id, values["phase_instance_id"], values["pass_instance_id"], values["kind"],
                          values["task"], values["slot"], values["fix_pass"], at, event.event_id))
    elif kind == "finding_opened":
        row = db.execute("INSERT OR IGNORE INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                         (machine, run_id, values["phase_instance_id"], values["finding_id"], values["severity"],
                          values["caught_by"], values["lens"], values["opened_round"], at, at, event.event_id))
    elif kind == "finding_batch_dispatched":
        row = db.execute("INSERT OR IGNORE INTO repair_rounds VALUES (?, ?, ?, ?, ?, ?, 'dispatched', ?, ?)",
                         (machine, run_id, values["phase_instance_id"], values["round"], at, values["covered"], at, event.event_id))
    else:
        if kind == "run_finished":
            _ = db.execute("UPDATE runs SET finished_at = ? WHERE machine = ? AND run_id = ?",
                           (at, machine, run_id))
        elif kind in ("phase_finished", "pass_finished"):
            table, key = {"phase_finished": ("phases", "phase_instance_id"),
                          "pass_finished": ("passes", "pass_instance_id")}[kind]
            _ = db.execute(f"UPDATE {table} SET state = ?, finished_at = ? WHERE machine = ? AND {key} = ?",
                           (values["state"], at, machine, values[key]))
        elif kind == "finding_verdict":
            _ = db.execute("UPDATE findings SET state = ?, state_at = ? " +
                           "WHERE machine = ? AND phase_instance_id = ? AND finding_id = ?",
                           (values["state"], at, machine, values["phase_instance_id"], values["finding_id"]))
        else:
            state = "landed" if kind == "finding_batch_landed" else "abandoned"
            _ = db.execute("UPDATE repair_rounds SET state = ?, state_at = ? " +
                           "WHERE machine = ? AND phase_instance_id = ? AND round = ?",
                           (state, at, machine, values["phase_instance_id"], values["round"]))
        return 0
    return row.rowcount


def collect_history_file(db: sqlite3.Connection, machine: str, path: Path) -> int:
    added = 0
    with db:
        for value in read_history_file(machine, path, cursor_at(db, machine, str(path))):
            if isinstance(value, FileCursor):
                save_cursor(db, machine, str(path), value)
            else:
                added += save_history_event(db, value)
    return added


def director_evidence(lines: Iterable[bytes], machine: str,
                      evidence: dict[Agent, tuple[Assignment, ...]]) -> None:
    seen: set[Agent] = set()
    for line in lines:
        record = json_fields(line)
        main = object_fields(record.get("main_agent"))
        agent_id = main.get("session_id")
        family = main.get("family")
        if not isinstance(agent_id, str) or not agent_id or family not in ("claude", "codex"):
            continue
        at = parse_timestamp(record.get("timestamp"))
        if at is None:
            continue
        agent: Agent = ClaudeSession(machine, agent_id) if family == "claude" else CodexThread(machine, agent_id)
        if agent in seen:
            continue
        seen.add(agent)
        assignment = Assignment(at, "director", None, True)
        if assignment not in evidence.get(agent, ()):
            evidence[agent] = (*evidence.get(agent, ()), assignment)


DIRECTOR_CURSOR = "director:"


@dataclass
class RunDirectors:
    offset: int
    identity: str
    starts: dict[Agent, datetime] = field(default_factory=dict)


def saved_directors(db: sqlite3.Connection, machine: str) -> dict[str, RunDirectors]:
    rows = db.execute("SELECT path, offset, context FROM cursors WHERE machine = ? AND path GLOB 'director:*'",
                      (machine,))
    runs = {path.removeprefix(DIRECTOR_CURSOR): RunDirectors(offset, identity)
            for path, offset, identity in cast(Iterable[tuple[str, int, str]], rows)}
    rows = db.execute("SELECT path, family, agent_id, at FROM director_starts WHERE machine = ?", (machine,))
    for path, family, agent_id, at in cast(Iterable[tuple[str, str, str, str]], rows):
        if path in runs:
            agent = ClaudeSession(machine, agent_id) if family == "claude" else CodexThread(machine, agent_id)
            runs[path].starts[agent] = datetime.fromisoformat(at)
    return runs


def read_directors(machine: str, saved: dict[str, RunDirectors]) -> dict[str, RunDirectors]:
    runs: dict[str, RunDirectors] = {}
    for path in sorted((history_root() / "runs").glob("*.jsonl")):
        try:
            stat = path.stat()
            identity = f"{stat.st_dev}:{stat.st_ino}"
            stamp = f"{identity}:{stat.st_mtime_ns}"
            previous = saved.get(str(path))
            run = RunDirectors(0, stamp)
            if previous and previous.identity.startswith(identity + ":"):
                if stat.st_size == previous.offset and stamp == previous.identity:
                    runs[str(path)] = previous
                    continue
                if stat.st_size > previous.offset:
                    run = RunDirectors(previous.offset, stamp, previous.starts.copy())
            with path.open("rb") as source:
                _ = source.seek(run.offset)
                evidence: dict[Agent, tuple[Assignment, ...]] = {}
                def new_lines() -> Iterator[bytes]:
                    for offset, line in complete_lines(source):
                        run.offset = offset + len(line)
                        yield line

                director_evidence(new_lines(), machine, evidence)
                for agent, entries in evidence.items():
                    _ = run.starts.setdefault(agent, entries[0].at)
                # A partial last line belongs to the next pass.
                runs[str(path)] = run
        except OSError:
            continue
    return runs


def save_directors(db: sqlite3.Connection, machine: str, saved: dict[str, RunDirectors],
                   runs: dict[str, RunDirectors]) -> dict[Agent, tuple[Assignment, ...]]:
    evidence: dict[Agent, tuple[Assignment, ...]] = {}
    for path in saved.keys() - runs.keys():
        _ = db.execute("DELETE FROM cursors WHERE machine = ? AND path = ?", (machine, DIRECTOR_CURSOR + path))
        _ = db.execute("DELETE FROM director_starts WHERE machine = ? AND path = ?", (machine, path))
    for path, run in runs.items():
        previous = saved.get(path)
        if run != previous:
            save_cursor(db, machine, DIRECTOR_CURSOR + path, FileCursor(run.offset, run.identity))
            if not previous or previous.starts != run.starts:
                _ = db.execute("DELETE FROM director_starts WHERE machine = ? AND path = ?", (machine, path))
                _ = db.executemany("INSERT INTO director_starts VALUES (?, ?, ?, ?, ?)",
                                   ((machine, path, identity_columns(agent)[1], agent.agent_id, at.isoformat())
                                    for agent, at in run.starts.items()))
        for agent, at in run.starts.items():
            assignment = Assignment(at, "director", None, True)
            if assignment not in evidence.get(agent, ()):
                evidence[agent] = (*evidence.get(agent, ()), assignment)
    return evidence


def local_directors(db: sqlite3.Connection, machine: str) -> dict[Agent, tuple[Assignment, ...]]:
    saved = saved_directors(db, machine)
    with db:
        return save_directors(db, machine, saved, read_directors(machine, saved))


def import_test_usage_sessions(db: sqlite3.Connection) -> set[Agent]:
    from scripts.production import staff
    from scripts.production.development_roles import is_test_kind

    try:
        membership = staff.local_snapshot()
    except staff.StaffAbsent:
        return set()
    except staff.StaffUnreadable as error:
        print(f"usage collect: producer starts: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return set()
    sessions: set[Agent] = set()
    starts: list[tuple[str, Family, str, str]] = []
    for row in membership.rows:
        if not is_test_kind(row.kind):
            continue
        if isinstance(row.ownership, staff.RecordedOwnership):
            host = staff.worktree_host(row.ownership.host)
            sessions.add(ClaudeSession(host, row.current_session) if row.ownership.family == "claude" else
                         CodexThread(host, row.current_session))
        for start in row.owner_receipts:
            if start.staff_id != row.id:
                continue
            host = staff.worktree_host(start.host)
            sessions.add(ClaudeSession(host, start.native_session) if start.family == "claude" else
                         CodexThread(host, start.native_session))
            if row.kind == "test_producer":
                starts.append((host, start.family, start.native_session, start.started_at.astimezone(timezone.utc).isoformat()))
    with db:
        _ = db.executemany("INSERT OR IGNORE INTO producer_usage_starts VALUES (?, ?, ?, ?)", starts)
    return sessions


def producer_starts(db: sqlite3.Connection, machine: str) -> dict[Agent, tuple[Assignment, ...]]:
    evidence: dict[Agent, tuple[Assignment, ...]] = {}
    rows = db.execute("SELECT family, agent_id, at FROM producer_usage_starts WHERE machine = ? ORDER BY at",
                      (machine,))
    for row in cast(Iterable[sqlite3.Row], rows):
        family, agent_id, at = cast(tuple[str, str, str], tuple(row))
        agent = ClaudeSession(machine, agent_id) if family == "claude" else CodexThread(machine, agent_id)
        assignment = Assignment(datetime.fromisoformat(at), "producer", None)
        evidence[agent] = (*evidence.get(agent, ()), assignment)
    return evidence


def role_source(path: Path) -> tuple[RoleLog, SourceState]:
    try:
        if not path.exists():
            return assignments(path), SourceState.MISSING
        return assignments(path), SourceState.READY
    except OSError:
        return RoleLog({}, ()), SourceState.UNREADABLE


def save_role_source(db: sqlite3.Connection, machine: str, log: RoleLog, state: SourceState) -> None:
    _ = db.execute("INSERT INTO role_log_sources VALUES (?, ?, ?, ?) " +
                   "ON CONFLICT(machine) DO UPDATE SET problems = excluded.problems, " +
                   "state = excluded.state, read_at = excluded.read_at",
                   (machine, len(log.problems), state.value, datetime.now(timezone.utc).isoformat()))


def save_turn_source(db: sqlite3.Connection, machine: str, family: SourceFamily, state: SourceState) -> None:
    at = datetime.now(timezone.utc).isoformat()
    _ = db.execute("INSERT INTO turn_sources VALUES (?, ?, ?, ?, ?) " +
                   "ON CONFLICT(machine, family) DO UPDATE SET state = excluded.state, " +
                   "read_at = excluded.read_at, last_complete_at = CASE " +
                   "WHEN excluded.state = 'ready' THEN excluded.last_complete_at " +
                   "ELSE turn_sources.last_complete_at END",
                   (machine, family, state.value, at, at if state is SourceState.READY else None))


def source_line(machine: str, source: str, added: int, state: SourceState, detail: str = "") -> None:
    unit = "turns" if source in ("claude", "codex", "agents", "document_jobs") else "outcomes"
    print(f"{machine} {source}: {added} {unit} added; {state.value}{detail}")


def source_paths(root: Path, family: LogFamily, *, claude_test_ids: set[str] | None = None
                 ) -> tuple[tuple[Path, ...], SourceState]:
    try:
        with os.scandir(root) as entries:
            root_entries = tuple(entries)
    except FileNotFoundError:
        return (), SourceState.MISSING
    except OSError:
        return (), SourceState.UNREADABLE
    patterns = {"claude": (("*", "*.jsonl"), ("*", "*", "subagents", "agent-*.jsonl")),
                "codex": (("*", "*", "*", "*.jsonl"),), "history": (("*.jsonl",),)}[family]
    if family != "history":
        patterns = (*patterns, *(parts[:-1] + (parts[-1] + ".zst",) for parts in patterns))
    paths: set[Path] = set()
    state = SourceState.READY

    def find(entries: Iterable[os.DirEntry[str]], remaining: tuple[tuple[str, ...], ...]) -> None:
        nonlocal state
        for entry in entries:
            matched = tuple(parts for parts in remaining if fnmatchcase(entry.name, parts[0]))
            if any(len(parts) == 1 for parts in matched):
                paths.add(Path(entry.path))
            children = tuple(parts[1:] for parts in matched if len(parts) > 1)
            if not children:
                continue
            try:
                if entry.is_dir():
                    with os.scandir(entry.path) as nested:
                        find(tuple(nested), children)
            except OSError:
                state = SourceState.PARTIAL

    find(root_entries, patterns)
    ordered = sorted(paths, key=lambda path: (path.parent.name == "subagents", path))
    if family != "claude" or not claude_test_ids:
        return tuple(ordered), state
    unique: list[Path] = []
    files: set[tuple[int, int]] = set()
    for path in ordered:
        agent = claude_identity("", path)
        if (agent.parent_id if isinstance(agent, ClaudeSubagent) else agent.agent_id) not in claude_test_ids:
            unique.append(path)
            continue
        try:
            stat = path.stat()
        except OSError:
            state = SourceState.PARTIAL
            continue
        identity = (stat.st_dev, stat.st_ino)
        if identity not in files:
            files.add(identity)
            unique.append(path)
    return tuple(unique), state


def codex_scan_paths(root: Path, contexts: dict[str, str], test_ids: set[str]) -> tuple[dict[Path, str | None], SourceState]:
    paths, state = source_paths(root, "codex")
    sources: dict[Path, str | None] = dict.fromkeys(paths)
    if not test_ids:
        return sources, state
    groups: dict[str, list[Path]] = {}
    stats: dict[Path, os.stat_result] = {}
    for path in paths:
        try:
            info = path.stat()
        except OSError:
            continue
        identity = f"{info.st_dev}:{info.st_ino}"
        stats[path] = info
        groups.setdefault(identity, []).append(path)
    known: dict[str, dict[str, str]] = {}
    cursor_fields: dict[Path, dict[str, object]] = {}
    for path, context in contexts.items():
        if Path(path).is_relative_to(root):
            fields = json_fields(context)
            for identity, name in codex_source_names(Path(path), fields).items():
                _ = known.setdefault(identity, {}).setdefault(name.opening_digest, name.basename)
            cursor_fields[Path(path)] = fields
    for identity, aliases in groups.items():
        # The cursor follows the path. The turn key follows the file.
        path = next((path for path in aliases
                     if codex_source_identity(cursor_fields.get(path, {}).get("identity")) == identity), aliases[0])
        basename = uncompressed_path(path).name
        candidates = known.get(identity, {})
        fields = cursor_fields.get(path, {})
        info = stats[path]
        saved_agent = fields.get("agent")
        saved_digest = fields.get("codex_opening_digest")
        if (codex_source_identity(fields.get("identity")) == identity and fields.get("size") == info.st_size
                and fields.get("mtime") == info.st_mtime_ns and fields.get("ctime") == info.st_ctime_ns
                and isinstance(saved_agent, str)):
            if saved_agent not in test_ids:
                continue
        else:
            saved_digest = None
        if not isinstance(saved_digest, str) or not saved_digest:
            try:
                with open_transcript(path) as source:
                    opening = source.readline()
                record = json_fields(opening)
            except (OSError, ValueError, RecursionError):
                continue
            native = object_fields(record.get("payload")).get("id")
            if record.get("type") != "session_meta" or not isinstance(native, str) or native not in test_ids:
                continue
            saved_digest = codex_opening_digest(opening)
        # A new file can reuse a deleted file's inode.
        sources[path] = candidates.get(saved_digest, basename)
        for alias in aliases:
            if alias != path:
                del sources[alias]
    return sources, state


def job_usage_paths() -> tuple[tuple[Path, ...], SourceState]:
    try:
        return tuple(sorted(path for path in job_usage_folder().iterdir() if path.suffix == ".json")), SourceState.READY
    except FileNotFoundError:
        return (), SourceState.MISSING
    except OSError:
        return (), SourceState.UNREADABLE


def local_job_usage(db: sqlite3.Connection, machine: str, resolver: RoleResolver) -> None:
    paths, state = job_usage_paths()
    if state is SourceState.MISSING:
        return
    added = 0
    for path in paths:
        try:
            receipt = decode_job_usage(json_fields(path.read_bytes()), path.name)
            added += save_job_usage(db, machine, receipt, resolver)
        except (OSError, ValueError) as error:
            state = SourceState.PARTIAL
            print(f"usage collect: {path.name}: {' '.join(str(error).splitlines())}", file=sys.stderr)
    with db:
        save_turn_source(db, machine, "document_jobs", state)
    source_line(machine, "document_jobs", added, state)


def collect_local(db: sqlite3.Connection, args: CommandLine, test_sessions: set[Agent]) -> None:
    producers = producer_starts(db, args.machine)
    test_ids = test_ids_by_family(args.machine, test_sessions.union(producers))
    claude, claude_state = source_paths(args.claude_root, "claude", claude_test_ids=test_ids["claude"])
    contexts: dict[str, str] = {}
    if test_ids["codex"]:
        cursors = db.execute("SELECT path, context FROM cursors WHERE machine = ? AND context IS NOT NULL",
                             (args.machine,))
        contexts = dict(cast(Iterable[tuple[str, str]], cursors))
    codex, codex_state = codex_scan_paths(args.codex_root, contexts, test_ids["codex"])
    history, history_state = source_paths(history_root() / "runs", "history")
    log, log_state = role_source(args.agents_log)
    resolver = RoleResolver(log, known_sessions(db, args.machine, claude), local_directors(db, args.machine),
                            producers=producers)
    with db:
        if log_state is not SourceState.UNREADABLE:
            reattribute(db, args.machine, resolver)
        save_role_source(db, args.machine, log, log_state)
    sources: dict[LogFamily, tuple[Iterable[Path], SourceState]] = {
        "claude": (claude, claude_state),
        "codex": (codex, codex_state),
        "history": (history, history_state),
    }
    for family, (paths, state) in sources.items():
        added = 0
        for path in paths:
            try:
                added += (collect_history_file(db, args.machine, path) if family == "history"
                          else collect_file(db, args.machine, str(path), path, family, resolver,
                                            codex_name=codex.get(path) if family == "codex" else None))
            except OSError:
                state = SourceState.PARTIAL
        with db:
            save_turn_source(db, args.machine, family, state)
        source_line(args.machine, family, added, state)
    source_line(args.machine, "agents", 0, log_state, f"; {len(log.problems)} problems")
    local_job_usage(db, args.machine, resolver)


# Only the bootstrap is a separate program; all reading uses this module.
def bootstrap_program(call: str) -> str:
    """Load the supplied reader modules and run the caller's final statement."""
    return """
import json, sys, types
request = json.load(sys.stdin)
for name in ('scripts', 'scripts.lib', 'scripts.usage'):
    package = types.ModuleType(name)
    package.__path__ = []
    sys.modules[name] = package
for name, source in request['modules'].items():
    module = types.ModuleType(name)
    module.__file__ = '/' + name.replace('.', '/') + '.py'
    module.__package__ = name.rpartition('.')[0]
    sys.modules[name] = module
    exec(compile(source, module.__file__, 'exec'), module.__dict__)
""" + call + "\n"


REMOTE_BOOTSTRAP = bootstrap_program("sys.modules['scripts.usage.collect'].read_mac("
                                     + "request['cursors'], request['contexts'], request['test_ids'])")


def emit_remote(record: dict[str, object]) -> None:
    print(json.dumps(record, separators=(",", ":")), flush=True)


def send_role_log(path: Path) -> None:
    emit_remote({"type": "file", "path": str(path), "kind": "agents"})
    try:
        with path.open("rb") as source:
            while data := source.read(262144):
                emit_remote({"type": "chunk", "data": base64.b64encode(data).decode("ascii")})
        state = SourceState.READY
    except FileNotFoundError:
        state = SourceState.MISSING
    except OSError:
        state = SourceState.UNREADABLE
    emit_remote({"type": "end", "state": state.value})


def agent_record(agent: Agent) -> dict[str, object]:
    identity: dict[str, object] = {"machine": agent.machine, "id": agent.agent_id}
    if isinstance(agent, ClaudeSubagent):
        identity.update(kind="subagent", parent_id=agent.parent_id)
    else:
        identity["kind"] = "session" if isinstance(agent, ClaudeSession) else "thread"
    return identity


def measurement_record(value: ThreadMeasurement) -> dict[str, object]:
    if isinstance(value, Folder):
        return {"type": "measurement", "kind": "folder", "agent": agent_record(value.agent),
                "folder": value.folder}
    kind = ("turn" if isinstance(value, Turn) else "compaction" if isinstance(value, Compaction)
            else "opening" if isinstance(value, Opening) else "edit")
    record: dict[str, object] = {
        "type": "measurement", "kind": kind,
        "agent": agent_record(value.agent), "at": value.at.isoformat(),
    }
    if isinstance(value, Edit):
        record["key"] = value.key
    if isinstance(value, Turn):
        tokens = value.tokens
        record.update(key=value.key,
                      model=value.model.value if isinstance(value.model, ReportedModel) else None,
                      effort=value.effort.value if isinstance(value.effort, ReportedEffort) else None,
                      tokens={"input": tokens.input, "cache_write_5m": tokens.cache_write_5m,
                              "cache_write_1h": tokens.cache_write_1h, "cache_read": tokens.cache_read,
                              "output": tokens.output}, before_first_edit=value.before_first_edit,
                      activity=activity_name(value.activity), wait_action=wait_action(value.activity))
    return record


def history_record(event: RunHistoryEvent) -> dict[str, object]:
    return {"type": "outcome", "kind": event.kind, "machine": event.machine, "run_id": event.run_id,
            "event_id": event.event_id, "at": event.at.isoformat(),
            "fields": {name: history_column(event, name) for name in event.fields}}


def read_mac(offsets: dict[str, int], contexts: dict[str, str], test_ids: dict[Family, list[str]]) -> None:
    """Run from the in-memory modules on the Mac; never open a database there."""
    home = Path.home()
    claude, claude_state = source_paths(home / ".claude/projects", "claude", claude_test_ids=set(test_ids["claude"]))
    codex, codex_state = codex_scan_paths(home / ".codex/sessions", contexts, set(test_ids["codex"]))
    history, history_state = source_paths(history_root() / "runs", "history")
    emit_remote({"type": "manifest", "claude": [str(path) for path in claude],
                 "claude_state": claude_state.value, "codex_state": codex_state.value,
                 "history_state": history_state.value})
    send_role_log(state_dir() / "agents.jsonl")
    prior_runs: dict[str, RunDirectors] = {}
    for key, offset in offsets.items():
        if key.startswith(DIRECTOR_CURSOR):
            identity, starts = cast(tuple[str, list[tuple[str, str, str]]], json.loads(contexts[key]))
            run = RunDirectors(offset, identity)
            for family_name, agent_id, at in starts:
                agent = ClaudeSession("mac", agent_id) if family_name == "claude" else CodexThread("mac", agent_id)
                run.starts[agent] = datetime.fromisoformat(at)
            prior_runs[key.removeprefix(DIRECTOR_CURSOR)] = run
    runs = read_directors("mac", prior_runs)
    for name, run in runs.items():
        for agent, start in run.starts.items():
            emit_remote({"type": "director", "agent": agent_record(agent), "path": name,
                         "at": start.isoformat(), "role": "director", "approximate": True})
    emit_remote({"type": "attribution_ready", "runs": [
        {"path": name, "offset": run.offset, "identity": run.identity} for name, run in runs.items()]})
    sources: dict[LogFamily, Iterable[Path]] = {"claude": claude, "codex": codex, "history": history}
    for family, paths in sources.items():
        for path in paths:
            name = str(path)
            try:
                previous = offsets.get(name, 0)
                codex_name = codex.get(path) if family == "codex" else None
                if codex_name is None and path.stat().st_size == previous:
                    continue
                if codex_name is not None:
                    saved = contexts.get(name, "")
                    values = read_file("mac", path, "codex", previous if saved else 0, saved, codex_name=codex_name)
                else:
                    values = (read_history_file("mac", path, previous) if family == "history"
                              else read_file("mac", path, family, previous))
                started = False
                for value in values:
                    if not started:
                        emit_remote({"type": "file", "kind": family, "path": name})
                        started = True
                    record: dict[str, object] = ({"type": "cursor", "offset": value.offset}
                                                 if isinstance(value, FileCursor) else history_record(value)
                                                 if isinstance(value, RunHistoryEvent) else measurement_record(value))
                    record.update(path=name, family=family)
                    if codex_name is not None and isinstance(value, FileCursor):
                        record["context"] = value.context
                    emit_remote(record)
            except OSError:
                emit_remote({"type": "problem", "family": family, "path": name})
    receipts, state = job_usage_paths()
    for path in receipts:
        try:
            receipt = decode_job_usage(json_fields(path.read_bytes()), path.name)
            emit_remote({"type": "job_usage", "name": path.name, "receipt": encode_job_usage(receipt)})
        except (OSError, ValueError):
            state = SourceState.PARTIAL
    if state is not SourceState.MISSING:
        emit_remote({"type": "job_usage_state", "state": state.value})


class RemoteReadFailed(Exception):
    """The remote stream is incomplete or contains a record we cannot read."""


class RemoteFileUnreadable(Exception):
    """Discard this file's measurements, then continue reading other files."""


def remote_string(record: dict[str, object], name: str) -> str:
    value = record.get(name)
    if not isinstance(value, str) or not value:
        raise RemoteReadFailed(f"remote {name} missing or invalid")
    return value


def remote_integer(record: dict[str, object], name: str) -> int:
    value = record.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= MAX_SQLITE_INTEGER:
        raise RemoteReadFailed(f"remote {name} missing or invalid")
    return value


def remote_object(record: dict[str, object], name: str) -> dict[str, object]:
    value = record.get(name)
    if not isinstance(value, dict):
        raise RemoteReadFailed(f"remote {name} missing or invalid")
    return cast(dict[str, object], value)


def remote_state(record: dict[str, object], name: str) -> SourceState:
    try:
        return SourceState(remote_string(record, name))
    except ValueError as error:
        raise RemoteReadFailed(f"invalid remote {name}") from error


def remote_agent(identity: dict[str, object], machine: str) -> Agent:
    if remote_string(identity, "machine") != machine:
        raise RemoteReadFailed("remote agent names another machine")
    agent_id = remote_string(identity, "id")
    kind = remote_string(identity, "kind")
    if kind == "session":
        return ClaudeSession(machine, agent_id)
    if kind == "subagent":
        return ClaudeSubagent(machine, remote_string(identity, "parent_id"), agent_id)
    if kind == "thread":
        return CodexThread(machine, agent_id)
    raise RemoteReadFailed("invalid remote agent kind")


def remote_director(record: dict[str, object], machine: str) -> EstimatedDirectorAssignment:
    agent = remote_agent(remote_object(record, "agent"), machine)
    if isinstance(agent, ClaudeSubagent):
        raise RemoteReadFailed("invalid remote director identity")
    at = parse_timestamp(remote_string(record, "at"))
    if at is None:
        raise RemoteReadFailed("invalid remote director time")
    if remote_string(record, "role") != "director" or record.get("approximate") is not True:
        raise RemoteReadFailed("remote assignment is not an estimated director")
    return EstimatedDirectorAssignment(agent, at)


def remote_history_event(record: dict[str, object], machine: str, run_id: str) -> RunHistoryEvent:
    if remote_string(record, "machine") != machine or remote_string(record, "run_id") != run_id:
        raise RemoteReadFailed("remote outcome names another run")
    kind_value = remote_string(record, "kind")
    if kind_value not in HISTORY_FIELDS:
        raise RemoteReadFailed("unknown remote outcome kind")
    kind = kind_value
    event_id = remote_string(record, "event_id")
    at = parse_timestamp(remote_string(record, "at"))
    if at is None:
        raise RemoteReadFailed("invalid remote outcome time")
    raw = remote_object(record, "fields")
    fields: dict[str, HistoryField] = {}
    for name, _, rule in HISTORY_FIELDS[kind]:
        if name not in raw:
            raise RemoteReadFailed(f"remote outcome {name} missing")
        if raw[name] is None:
            fields[name] = EventFieldNotCarried()
        elif rule == "text":
            # An explicitly reported empty string remains distinct from null.
            if not isinstance(raw[name], str):
                raise RemoteReadFailed(f"invalid remote outcome {name}")
            fields[name] = cast(str, raw[name])
        else:
            fields[name] = remote_integer(raw, name)
    try:
        validate_history_fields(kind, fields)
    except ValueError as error:
        raise RemoteReadFailed(str(error)) from error
    return RunHistoryEvent(machine, run_id, event_id, kind, at, fields)


def remote_measurement(record: dict[str, object], machine: str, family: Family) -> ThreadMeasurement:
    agent = remote_agent(remote_object(record, "agent"), machine)
    if (family == "claude" and isinstance(agent, CodexThread)
            or family == "codex" and not isinstance(agent, CodexThread)):
        raise RemoteReadFailed("invalid remote agent kind")
    measurement_kind = remote_string(record, "kind")
    if measurement_kind == "folder":
        folder = record.get("folder")
        if not isinstance(folder, str):
            raise RemoteReadFailed("remote folder missing or invalid")
        return Folder(agent, folder)
    at = parse_timestamp(remote_string(record, "at"))
    if at is None:
        raise RemoteReadFailed("invalid remote measurement time")
    if measurement_kind == "compaction":
        return Compaction(agent, at)
    if measurement_kind == "opening":
        return Opening(agent, at)
    if measurement_kind == "edit":
        key = remote_string(record, "key")
        return Edit(agent, key, at)
    if measurement_kind != "turn":
        raise RemoteReadFailed("unknown remote measurement kind")
    tokens = remote_object(record, "tokens")
    # Explicit null denotes unreported; a missing field is a failed read.
    if "model" not in record or "effort" not in record:
        raise RemoteReadFailed("remote model or effort missing")
    model: Model = (ModelNotReported() if record["model"] is None
                    else ReportedModel(remote_string(record, "model")))
    effort: Effort = (EffortNotReported() if record["effort"] is None
                      else ReportedEffort(remote_string(record, "effort")))
    before = record.get("before_first_edit")
    if not isinstance(before, bool):
        raise RemoteReadFailed("remote first edit flag missing or invalid")
    if "activity" not in record or "wait_action" not in record:
        raise RemoteReadFailed("remote activity missing")
    try:
        activity = decode_activity(record["activity"], record["wait_action"])
    except ValueError as error:
        raise RemoteReadFailed(f"invalid remote activity: {error}") from error
    return Turn(agent, remote_string(record, "key"), at, model, effort,
                RawTokens(remote_integer(tokens, "input"), remote_integer(tokens, "cache_write_5m"),
                          remote_integer(tokens, "cache_write_1h"), remote_integer(tokens, "cache_read"),
                          remote_integer(tokens, "output")), before, activity)


def remote_records(lines: Iterable[str]) -> Iterator[dict[str, object]]:
    for line in lines:
        if not line.endswith("\n"):
            raise RemoteReadFailed("remote connection cut inside a record")
        if line.startswith("rc="):
            if line.strip() != "rc=0":
                raise RemoteReadFailed(line.strip())
            yield {"type": "success"}
            return
        if not line.strip():
            continue
        record = json_fields(line)
        if not record:
            raise RemoteReadFailed("invalid remote stream")
        yield record
    raise RemoteReadFailed("remote command status missing")


def receive_file(records: Iterator[dict[str, object]], path: Path) -> SourceState:
    with path.open("wb") as output:
        for record in records:
            if record.get("type") == "end":
                state = remote_state(record, "state")
                if state not in (SourceState.READY, SourceState.MISSING, SourceState.UNREADABLE):
                    raise RemoteReadFailed("invalid remote file state")
                return state
            if record.get("type") != "chunk":
                raise RemoteReadFailed("incomplete remote file")
            try:
                # An empty chunk is valid, though the reader never needs one.
                data = record.get("data")
                if not isinstance(data, str):
                    raise RemoteReadFailed("remote file bytes missing")
                _ = output.write(base64.b64decode(data, validate=True))
            except ValueError as error:
                raise RemoteReadFailed("invalid remote file bytes") from error
    raise RemoteReadFailed("remote file status missing")


@dataclass(frozen=True)
class RoleSnapshotPending:
    pass


@dataclass(frozen=True)
class RoleSourceSnapshot:
    log: RoleLog
    state: SourceState


@dataclass
class MacReadProgress:
    states: dict[LogFamily, SourceState] = field(default_factory=lambda: {
        family: SourceState.UNREACHABLE for family in LOG_FAMILIES})
    totals: dict[LogFamily, int] = field(default_factory=lambda: {family: 0 for family in LOG_FAMILIES})
    completed_files: int = 0
    role_snapshot: RoleSourceSnapshot | RoleSnapshotPending = field(default_factory=RoleSnapshotPending)
    job_state: SourceState = SourceState.MISSING
    job_turns: int = 0


def receive_measurements(db: sqlite3.Connection, records: Iterator[dict[str, object]],
                         machine: str, path: str, family: LogFamily, resolver: RoleResolver) -> int:
    added = 0
    # A merge into an earlier row also belongs to this file's transaction.
    with db:
        for record in records:
            if remote_string(record, "path") != path or remote_string(record, "family") != family:
                raise RemoteReadFailed("remote file changed before its cursor")
            if record.get("type") == "cursor":
                context = record.get("context")
                save_cursor(db, machine, path, FileCursor(remote_integer(record, "offset"),
                                                          context if isinstance(context, str) else None))
                return added
            if record.get("type") == "problem":
                raise RemoteFileUnreadable()
            if family == "history":
                if record.get("type") != "outcome":
                    raise RemoteReadFailed("unexpected remote outcome record")
                added += save_history_event(db, remote_history_event(record, machine, Path(path).stem))
                continue
            if record.get("type") != "measurement":
                raise RemoteReadFailed("unexpected remote measurement record")
            added += save_measurement(db, remote_measurement(record, machine, family), resolver)
    raise RemoteReadFailed("remote file cursor missing")


def consume_remote(db: sqlite3.Connection, lines: Iterable[str], machine: str, scratch: Path,
                   progress: MacReadProgress) -> None:
    records = remote_records(lines)
    manifest = next(records)
    if manifest.get("type") != "manifest":
        raise RemoteReadFailed("remote inventory missing")
    raw_paths = manifest.get("claude")
    if not isinstance(raw_paths, list):
        raise RemoteReadFailed("remote session paths missing")
    paths: list[Path] = []
    for path in cast(list[object], raw_paths):
        if not isinstance(path, str) or not path:
            raise RemoteReadFailed("invalid remote session path")
        paths.append(Path(path))
    for family in LOG_FAMILIES:
        progress.states[family] = remote_state(manifest, f"{family}_state")
    snapshot: RoleSourceSnapshot | RoleSnapshotPending = RoleSnapshotPending()
    starts: dict[str, dict[Agent, datetime]] = {}
    resolver = RoleResolver(RoleLog({}, ()), known_sessions(db, machine, paths))
    attribution_ready = False
    received_path = scratch / "source"
    for record in records:
        record_type = record.get("type")
        if record_type == "success":
            if not attribution_ready:
                raise RemoteReadFailed("remote attribution snapshot incomplete")
            return
        if record_type == "attribution_ready":
            if attribution_ready or not isinstance(snapshot, RoleSourceSnapshot):
                raise RemoteReadFailed("unexpected remote attribution marker")
            inventory = record.get("runs")
            if not isinstance(inventory, list):
                raise RemoteReadFailed("remote director inventory missing")
            runs: dict[str, RunDirectors] = {}
            for item in cast(list[object], inventory):
                fields = object_fields(item)
                name = remote_string(fields, "path")
                runs[name] = RunDirectors(remote_integer(fields, "offset"), remote_string(fields, "identity"),
                                          starts.pop(name, {}))
            if starts:
                raise RemoteReadFailed("remote director path missing")
            with db:
                directors = save_directors(db, machine, saved_directors(db, machine), runs)
                resolver = RoleResolver(snapshot.log, resolver.sessions, directors, producers=producer_starts(db, machine))
                if snapshot.state is not SourceState.UNREADABLE:
                    reattribute(db, machine, resolver)
                save_role_source(db, machine, snapshot.log, snapshot.state)
            progress.role_snapshot = snapshot
            attribution_ready = True
            continue
        if record_type == "job_usage" and attribution_ready:
            try:
                receipt = decode_job_usage(remote_object(record, "receipt"), remote_string(record, "name"))
                progress.job_turns += save_job_usage(db, machine, receipt, resolver)
                progress.completed_files += 1
                if progress.job_state is SourceState.MISSING:
                    progress.job_state = SourceState.READY
            except (ValueError, RemoteReadFailed):
                progress.job_state = SourceState.PARTIAL
            continue
        if record_type == "job_usage_state" and attribution_ready:
            state = remote_state(record, "state")
            if progress.job_state is not SourceState.PARTIAL:
                progress.job_state = state
            continue
        if record_type == "director":
            if attribution_ready or isinstance(snapshot, RoleSnapshotPending):
                raise RemoteReadFailed("unexpected remote director evidence")
            evidence = remote_director(record, machine)
            starts.setdefault(remote_string(record, "path"), {})[evidence.agent] = evidence.at
            continue
        if record_type == "problem":
            family_name = remote_string(record, "family")
            if not attribution_ready or family_name not in LOG_FAMILIES:
                raise RemoteReadFailed("unexpected remote source problem")
            progress.states[family_name] = SourceState.PARTIAL
            continue
        if record_type != "file":
            raise RemoteReadFailed("unexpected remote record")
        kind = remote_string(record, "kind")
        path = remote_string(record, "path")
        if kind == "agents":
            if attribution_ready or isinstance(snapshot, RoleSourceSnapshot):
                raise RemoteReadFailed("unexpected remote attribution file")
            file_state = receive_file(records, received_path)
            log = assignments(received_path) if file_state is SourceState.READY else RoleLog({}, ())
            snapshot = RoleSourceSnapshot(log, file_state)
            received_path.unlink()
        elif kind in LOG_FAMILIES and attribution_ready:
            family = kind
            try:
                added = receive_measurements(db, records, machine, path, family, resolver)
            except RemoteFileUnreadable:
                progress.states[family] = SourceState.PARTIAL
                continue
            progress.totals[family] += added
            progress.completed_files += 1
        else:
            raise RemoteReadFailed("unexpected remote file kind or order")
    raise RemoteReadFailed("remote command status missing")


def test_ids_by_family(machine: str, sessions: Iterable[Agent]) -> dict[Family, set[str]]:
    ids: dict[Family, set[str]] = {"claude": set(), "codex": set()}
    for agent in sessions:
        if agent.machine == machine:
            ids["codex" if isinstance(agent, CodexThread) else "claude"].add(agent.agent_id)
    return ids


def reader_payload(offsets: dict[str, int], contexts: dict[str, str] | None = None,
                   test_ids: dict[Family, set[str]] | None = None) -> str:
    root = Path(__file__).resolve().parents[2]
    # The bootstrap runs each module in this order, so collect comes after its imports.
    modules = {name: (root / relative).read_text(encoding="utf-8") for name, relative in (
        ("scripts.lib.unit_runs", "scripts/lib/unit_runs.py"),
        ("scripts.usage.activity", "scripts/usage/activity.py"),
        ("scripts.usage.agents_log", "scripts/usage/agents_log.py"),
        ("scripts.lib.transcripts", "scripts/lib/transcripts.py"),
        ("scripts.usage.rollouts", "scripts/usage/rollouts.py"),
        ("scripts.usage.collect", "scripts/usage/collect.py"),
    )}
    ids: dict[Family, set[str]] = test_ids or {"claude": set(), "codex": set()}
    return json.dumps({"modules": modules, "cursors": offsets, "contexts": contexts or {},
                       "test_ids": {family: sorted(native_ids) for family, native_ids in ids.items()}},
                      separators=(",", ":"))


def buffer_mac(output: Iterable[str], spool: TextIO, local_complete: Event) -> None:
    # Hand the pipe to the main thread at a record boundary.
    for line in output:
        _ = spool.write(line)
        if local_complete.is_set():
            break


@dataclass(frozen=True)
class MacReadInProgress:
    directory: Path
    process: subprocess.Popen[str]
    output: Iterable[str]
    errors: TextIO
    spool: TextIO
    local_complete: Event
    buffered: Future[None]

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            _ = self.process.wait()


def collect_mac(db: sqlite3.Connection, test_sessions: set[Agent], resources: ExitStack) -> MacReadInProgress | RemoteReadFailed:
    """Start the Mac read. The pass owns the resources until both reads finish."""
    from scripts.lib import build_folders

    machine = "mac"
    test_ids = test_ids_by_family(machine, test_sessions.union(producer_starts(db, machine)))
    cursors = cast(Iterable[sqlite3.Row], db.execute("SELECT path, offset, context FROM cursors WHERE machine = ?",
                                                   (machine,)))
    offsets: dict[str, int] = {}
    contexts: dict[str, str] = {}
    for row in cursors:
        path, offset, context = cast(tuple[str, int, str | None], tuple(row))
        offsets[path] = offset
        if test_ids["codex"] and context is not None:
            contexts[path] = context
    for name, run in saved_directors(db, machine).items():
        contexts[DIRECTOR_CURSOR + name] = json.dumps((run.identity, [
            (identity_columns(agent)[1], agent.agent_id, at.isoformat()) for agent, at in run.starts.items()]))
    command = shlex.join(("python3", "-c", REMOTE_BOOTSTRAP)) + '; printf "\\nrc=%s\\n" "$?"'
    try:
        payload = reader_payload(offsets, contexts, test_ids)
        directory = resources.enter_context(build_folders.tool_folder("usage-mac"))
        errors = resources.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace"))
        spool = resources.enter_context(tempfile.TemporaryFile(mode="w+", encoding="utf-8"))
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as request:
            _ = request.write(payload)
            _ = request.seek(0)
            process = resources.enter_context(subprocess.Popen(
                ["ssh", "-o", "BatchMode=yes", MAC_HOST, command],
                stdin=request, stdout=subprocess.PIPE, stderr=errors,
                text=True, encoding="utf-8", errors="strict"))
        output = process.stdout
        if output is None:
            process.terminate()
            raise RemoteReadFailed("ssh produced no stream")
        local_complete = Event()
        pool = resources.enter_context(ThreadPoolExecutor(max_workers=1))
        started = MacReadInProgress(directory, process, output, errors, spool, local_complete,
                                    pool.submit(buffer_mac, output, spool, local_complete))
        # Stop ssh before the pool joins the reader if local collection fails.
        _ = resources.callback(started.stop)
        return started
    except (OSError, UnicodeError, RemoteReadFailed) as error:
        return RemoteReadFailed(str(error))


def finish_mac(db: sqlite3.Connection, started: MacReadInProgress | RemoteReadFailed) -> None:
    machine = "mac"
    progress = MacReadProgress()
    detail = ""
    ssh_detail = ""
    try:
        if isinstance(started, RemoteReadFailed):
            raise started
        try:
            started.local_complete.set()
            started.buffered.result()
            _ = started.spool.seek(0)
            consume_remote(db, chain(started.spool, started.output), machine, started.directory, progress)
            status = started.process.wait()
            if status != 0:
                raise RemoteReadFailed(f"ssh exited {status}")
        finally:
            started.stop()
            _ = started.errors.seek(0)
            ssh_detail = next((line.strip() for line in started.errors if line.strip()), "")
    except (OSError, UnicodeError, RemoteReadFailed) as error:
        state = SourceState.PARTIAL if progress.completed_files else SourceState.UNREACHABLE
        progress.states = {family: state for family in LOG_FAMILIES}
        if progress.job_state is not SourceState.MISSING:
            progress.job_state = SourceState.PARTIAL
        detail = " (" + (ssh_detail or " ".join(str(error).splitlines())) + ")"
        if isinstance(progress.role_snapshot, RoleSnapshotPending):
            with db:
                # Keep the previous problem count until a new snapshot commits.
                _ = db.execute("INSERT INTO role_log_sources VALUES (?, 0, 'unreachable', ?) " +
                               "ON CONFLICT(machine) DO UPDATE SET state = excluded.state, read_at = excluded.read_at",
                               (machine, datetime.now(timezone.utc).isoformat()))
    with db:
        for family in LOG_FAMILIES:
            save_turn_source(db, machine, family, progress.states[family])
        if progress.job_state is not SourceState.MISSING:
            save_turn_source(db, machine, "document_jobs", progress.job_state)
    for family in LOG_FAMILIES:
        source_line(machine, family, progress.totals[family], progress.states[family], detail)
    if progress.job_state is not SourceState.MISSING:
        source_line(machine, "document_jobs", progress.job_turns, progress.job_state, detail)
    snapshot = progress.role_snapshot
    if isinstance(snapshot, RoleSourceSnapshot):
        source_line(machine, "agents", 0, snapshot.state, f"; {len(snapshot.log.problems)} problems")
    else:
        source_line(machine, "agents", 0, SourceState.UNREACHABLE, detail)


def store_path() -> Path:
    return state_dir() / "usage.db"


class CommandLine(argparse.Namespace):
    db: Path
    machine: str
    claude_root: Path
    codex_root: Path
    agents_log: Path
    no_mac: bool
    readings: Path
    baseline_readings: Path
    account_roles: Path
    claude_repo: Path
    production_docs: ProductionScope
    durability: LedgerDurability

    def __init__(self, readings: Path, baseline_readings: Path, account_roles: Path, claude_repo: Path,
                 production_docs: ProductionScope) -> None:
        super().__init__()
        self.db = store_path()
        self.machine = "natedev"
        self.claude_root = Path.home() / ".claude/projects"
        self.codex_root = Path.home() / ".codex/sessions"
        self.agents_log = state_dir() / "agents.jsonl"
        self.no_mac = False
        self.readings = readings
        self.baseline_readings = baseline_readings
        self.account_roles = account_roles
        self.claude_repo = claude_repo
        self.production_docs = production_docs
        self.durability = LedgerDurability.DURABLE


def _default_arguments() -> CommandLine:
    # Only local passes need the outcomes module.
    from scripts.usage import outcomes

    defaults = outcomes.default_paths()
    return CommandLine(defaults.readings, defaults.baseline_readings, defaults.account_roles,
                       defaults.claude_repo, defaults.production_docs)


def collect_now() -> None:
    """Wait for the pass lock and refresh the ledger before a report reads it."""
    print("usage: collecting new usage data first", file=sys.stderr)
    try:
        args = _default_arguments()
        args.db.parent.mkdir(parents=True, exist_ok=True)
        with Path(str(args.db) + ".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            with redirect_stdout(None):
                status = collect_pass(args)
        if status:
            print(f"usage: collection failed with status {status}. Reading stored data.", file=sys.stderr)
    except Exception as error:
        reason = " ".join(str(error).splitlines())
        print(f"usage: collection failed. Reading stored data. {reason}", file=sys.stderr)


@dataclass(frozen=True)
class DefaultStore:
    def for_report(self) -> Path:
        path = store_path()
        if path == Path.home() / ".local/state/usage-model/usage.db":
            collect_now()
        return path


def main(argv: Sequence[str] = ()) -> int:
    if not argv:
        print("usage collect: the usage reports collect on request; this start does nothing")
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--db", type=Path)
    _ = parser.add_argument("--machine")
    _ = parser.add_argument("--claude-root", type=Path)
    _ = parser.add_argument("--codex-root", type=Path)
    _ = parser.add_argument("--agents-log", type=Path)
    _ = parser.add_argument("--no-mac", action="store_true")
    _ = parser.add_argument("--readings", type=Path)
    _ = parser.add_argument("--baseline-readings", type=Path)
    _ = parser.add_argument("--account-roles", type=Path)
    _ = parser.add_argument("--claude-repo", type=Path)
    _ = parser.add_argument("--production-docs", type=Path)
    _ = parser.add_argument("--durability", type=LedgerDurability, choices=list(LedgerDurability),
                            help="full (default) syncs commits; off is for disposable ledgers")
    args = parser.parse_args(argv, namespace=_default_arguments())
    try:
        args.db.parent.mkdir(parents=True, exist_ok=True)
        with Path(str(args.db) + ".lock").open("a") as lock:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("usage collect: another pass is running")
                return 0
            return collect_pass(args)
    except StorePredatesFileNamedCodexKeys as error:
        print(f"collect: store version {error.version} predates file-named Codex keys; "
              + f"delete {args.db} and run the collector again to rebuild it", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as error:
        print("collect: database write failed: " + " ".join(str(error).splitlines()), file=sys.stderr)
        return 1


def collect_pass(args: CommandLine) -> int:
    from scripts.usage import outcomes
    db = sqlite3.connect(args.db)
    try:
        db.row_factory = sqlite3.Row
        _ = check_store_key_version(db)
        _ = db.execute(f"PRAGMA synchronous={args.durability.value.upper()}")
        _ = db.execute("PRAGMA journal_mode=WAL")
        _ = db.executescript(SCHEMA)
        migrate_store(db)
        test_sessions = import_test_usage_sessions(db)
        with ExitStack() as resources:
            started = None if args.no_mac else collect_mac(db, test_sessions, resources)
            collect_local(db, args, test_sessions)
            if started is not None:
                finish_mac(db, started)
            else:
                with db:
                    for family in LOG_FAMILIES:
                        save_turn_source(db, "mac", family, SourceState.SKIPPED)
                for source in (*LOG_FAMILIES, "agents"):
                    source_line("mac", source, 0, SourceState.SKIPPED)
        reader = outcomes.IncrementalLogReader(complete_lines, json_fields, cursor_at,
                                              lambda ledger, machine, path, offset:
                                              save_cursor(ledger, machine, path, FileCursor(offset)))
        for result in outcomes.collect(db, args.readings, args.baseline_readings, args.account_roles,
                                       args.claude_repo, args.production_docs, reader):
            state = (SourceState.READY if isinstance(result.state, outcomes.CompleteSourceRead)
                     else SourceState.MISSING if isinstance(result.state, outcomes.MissingSource)
                     else SourceState.UNREADABLE if isinstance(result.state, outcomes.UnreadableSource)
                     else SourceState.PARTIAL)
            with db:
                save_turn_source(db, "natedev", result.family, state)
            source_line("natedev", result.family, result.added, state)
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
