#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Find local Claude quota refusals and start safe, account-grouped moves."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone, tzinfo
from importlib import import_module
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict, cast
from uuid import NAMESPACE_URL, uuid4, uuid5
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
from scripts.lib import conf, file_lock, models_registry, registry_rows
from scripts.lib.transcripts import open_transcript, transcript_fields, transcript_paths, uncompressed_path
from scripts.lib.user_zone import user_zone
from scripts.accounts import accounts, move_faults, moves, next_moves, refusals, role_map
from scripts.agents import stop_results
from scripts.agents.remote import local_machine
from scripts.production import showrunners, staff
from scripts.whoami import account, quota_alert
from scripts.whoami import agent_accounts
from scripts.whoami.note_file import NumberedAccountLabel, canonical_label
from scripts.whoami import usage_store, weekly_windows
from scripts.whoami.run_out import WEEK
from scripts.whoami.quota_alert import (RefusedAt, _refusal_window, blocked_next_move_line, blocked_next_move_reason_key, notify_blocked_next_move,  # pyright: ignore[reportPrivateUsage]
                         BlockedHeadReason as BlockedHeadReason, NoTargetReading as NoTargetReading,
                         TargetReadingUnavailable as TargetReadingUnavailable,
                         TargetLoginExpired as TargetLoginExpired,
                         TargetLoginRenewalFailed as TargetLoginRenewalFailed,
                         TargetAtOrBelowThreshold as TargetAtOrBelowThreshold,
                         TargetUnresolvedRefusal as TargetUnresolvedRefusal,
                         TargetPreparationRefused,
                         TargetAccountUnavailable as TargetAccountUnavailable)
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.herdr.herdr_types import HerdrFailure

if TYPE_CHECKING:
    from scripts.herdr import herdr
    from scripts.message import sessions
else:
    sessions = import_module('scripts.message.sessions')
    herdr = import_module("scripts.herdr.herdr")


QUOTA_REFUSAL = "hit your usage limit"
# The check of the ended moves must not stop the watch pass.
ENDED_MOVE_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError, staff.StaffRefused, HerdrFailure)


CLAUDE_WEEKLY_LIMIT_PHRASE = "hit your weekly limit"
CLAUDE_LIMIT_PHRASES = ("hit your session limit", CLAUDE_WEEKLY_LIMIT_PHRASE)


def refusal_zone() -> tzinfo:
    """Use the production zone when available. Otherwise use the user's zone."""
    try:
        zone = next((runner["zone"] for runner in showrunners.registered_showrunners()), "")
    except (ImportError, OSError):
        zone = ""
    return ZoneInfo(zone) if zone else user_zone()


def _available_members(ids: tuple[str, ...]) -> tuple[str, ...]:
    if not ids:
        return ()
    try:
        record = staff.local_snapshot()
    except staff.StaffAbsent:
        record = staff.StaffSnapshot(())
    return tuple(identity for identity in ids if isinstance(staff.row_activity(
        row.id if (row := record.by_member_reference(identity)) is not None else moves.native_row_key(identity)),
        staff.RowAvailable))


@dataclass(frozen=True)
class NoSessionRefusal:
    """The session has no current transcript or assumed quota refusal."""


@dataclass(frozen=True)
class ContinuationDelivered:
    """The live owner accepted its continuation after the quota wait."""


@dataclass(frozen=True)
class ContinuationNotDelivered:
    reason: str


class LiveSessionMessenger(Protocol):
    def send_message(self, recipient: str, summary: str, text: str, *, key: str = "",
                     repeat_minutes: int = 0) -> Mapping[str, str]: ...
    def message_was_delivered(self, outcome: Mapping[str, object]) -> bool: ...


@dataclass(frozen=True)
class TranscriptRefusal:
    """A transcript refusal. `family` is the refusal's scope; `session_family` is the family of the session's work."""

    entry_id: str
    refused_at: RefusedAt
    window: refusals.RefusalWindow
    text: str
    reset: refusals.KnownReset | refusals.NoResetKnown = field(default_factory=refusals.NoResetKnown)
    family: refusals.ModelFamily | refusals.AllModels = refusals.ALL_MODELS
    session_family: refusals.ModelFamily | refusals.UnknownFamily = refusals.UNKNOWN_FAMILY


@dataclass(frozen=True)
class ProofRefusal:
    entry_id: str
    refused_at: RefusedAt
    window: refusals.KnownWindow | refusals.UnknownWindow
    reset: refusals.KnownReset | refusals.NoResetKnown = field(default_factory=refusals.NoResetKnown)
    family: refusals.ModelFamily | refusals.AllModels = refusals.ALL_MODELS
    session_family: refusals.ModelFamily | refusals.UnknownFamily = refusals.UNKNOWN_FAMILY


_assumed_refusals: ContextVar[Mapping[str, ProofRefusal]] = ContextVar("assumed_refusals", default={})


class FirstRefusalObservation(TypedDict):
    login: str
    window: refusals.RefusalWindowName
    reset: NotRequired[str]
    at: str
    family: NotRequired[str]


WatchTransition = Literal["requested", "cancelled", "continued", "waited", "no room", "retry", "group selected"]


class WatchedSession(TypedDict):
    entry_id: str
    state: WatchTransition
    move_id: str
    refusal: NotRequired[FirstRefusalObservation]
    retry_decision: NotRequired[str]


class WatchState(TypedDict):
    sessions: dict[str, WatchedSession]
    notices: dict[str, str]
    auto_move_notices: NotRequired[dict[str, str]]
    # The reason that alert 82 last sent for each queued head.
    move_fault_notices: NotRequired[dict[str, str]]
    auto_move_holds: NotRequired[dict[str, HoldStarted]]


class HoldStartedDocument(TypedDict):
    account: str
    at: str
    move_id: str
    percent: float
    group: NotRequired[accounts.ClaudeGroup]
    target: NotRequired[str]
    measure: NotRequired[str]
    minutes: float
    source: dict[str, object]


class WatchStateDocument(TypedDict):
    sessions: dict[str, WatchedSession]
    notices: dict[str, str]
    auto_move_notices: NotRequired[dict[str, str]]
    move_fault_notices: NotRequired[dict[str, str]]
    auto_move_holds: NotRequired[dict[str, HoldStartedDocument]]


@dataclass(frozen=True)
class GroupSelection:
    account: str | accounts.GroupNotConfigured
    transition: accounts.GroupTransition | accounts.NoGroupTransition

    @property
    def move_id(self) -> str | accounts.NoGroupTransition:
        return self.transition.move_id if isinstance(self.transition, accounts.GroupTransition) else self.transition


def _group_selection(selected: accounts.GroupAccounts, group: accounts.ClaudeGroup) -> GroupSelection:
    return GroupSelection(accounts.group_label(selected, group), accounts.group_transition(group))


def _read_group_selection(group: accounts.ClaudeGroup) -> GroupSelection:
    with role_map.supplied_role_map(accounts.read_role_map(fresh=True)):
        return _group_selection(accounts.group_accounts(), group)


class ObservedGroupSelectionChanged(Exception):
    """The selection changed before the watcher could write its decision."""


@contextmanager
def _write_for_selection(group: accounts.ClaudeGroup, expected: GroupSelection, *,
                         completion: bool = False) -> Generator[accounts.GroupSelectionClaim]:
    with accounts.claim_group_selection(group) as claim:
        if _read_group_selection(group) != expected or completion and accounts.group_completion_paused(group):
            raise ObservedGroupSelectionChanged()
        yield replace(claim, completion=True) if completion else claim


@dataclass(frozen=True)
class HoldRuleScope:
    group: accounts.ClaudeGroup
    target: str
    measure: next_moves.QuotaMeasure

    @classmethod
    def from_entry(cls, entry: next_moves.ClaudeGroupMove) -> HoldRuleScope:
        return cls(entry.group, entry.to, entry.measure)


@dataclass(frozen=True)
class UnboundHoldRule:
    """An older timer has no saved group, target, or measure."""


@dataclass(frozen=True)
class HoldStarted:
    account: str
    at: datetime
    move_id: str | accounts.NoGroupTransition
    percent: float
    duration: next_moves.ResolvedHold
    rule: HoldRuleScope | UnboundHoldRule = UnboundHoldRule()

    def __post_init__(self) -> None:
        if self.at.utcoffset() is None:
            raise ValueError("hold start needs a zone")


@dataclass(frozen=True)
class LeftAtMost:
    percent: float
    hold_mode: next_moves.HoldMode = next_moves.FixedHold(0)
    measure: next_moves.QuotaMeasure = next_moves.QuotaMeasure.ALL_MODELS


@dataclass(frozen=True)
class AutoMoveRule:
    entry_id: str
    group: accounts.ClaudeGroup
    to: str
    when: LeftAtMost
    fallback_targets: tuple[str, ...] = ()
    at_reset: next_moves.TargetReset | next_moves.NoTargetReset = next_moves.NO_TARGET_RESET

    @classmethod
    def from_entry(cls, entry: next_moves.ClaudeGroupMove) -> AutoMoveRule:
        return cls(entry.id, entry.group, entry.to, LeftAtMost(entry.at_percent, entry.hold_mode, entry.measure),
                   entry.fallback_targets, entry.at_reset)


@dataclass(frozen=True)
class WeeklyLimitMove:
    rule: AutoMoveRule
    selection: GroupSelection
    preparation: moves.MovePreparation


def _auto_move_heads(rules: Iterable[AutoMoveRule | UnreadableNextMoveLog]) -> dict[accounts.ClaudeGroup, AutoMoveRule]:
    heads: dict[accounts.ClaudeGroup, AutoMoveRule] = {}
    for rule in rules:
        if isinstance(rule, AutoMoveRule):
            _ = heads.setdefault(rule.group, rule)
    return heads


def _current_weekly_limit(event: TranscriptRefusal | ProofRefusal, selection: GroupSelection,
                          source_dir: Path, now: datetime, stale_after: timedelta) -> bool:
    if (not isinstance(event, TranscriptRefusal) or event.window != refusals.KnownWindow("weekly")
            or not isinstance(event.family, refusals.AllModels) or CLAUDE_WEEKLY_LIMIT_PHRASE not in event.text.casefold()
            or not isinstance(selection.account, str) or accounts.claude_config_label(source_dir) != selection.account):
        return False
    at = event.refused_at.at
    selected_at = selection.transition.at if isinstance(selection.transition, accounts.GroupTransition) else None
    if at > now or selected_at is not None and at < selected_at:
        return False
    return now < event.reset.at if isinstance(event.reset, refusals.KnownReset) else now - at <= stale_after


@dataclass(frozen=True)
class NoActiveAutoHold:
    """The rule has no active hold for this selection."""


def _current_saved_hold(holds: Mapping[str, HoldStarted], rule: AutoMoveRule,
                        selection: GroupSelection) -> HoldStarted | NoActiveAutoHold:
    hold = holds.get(rule.entry_id)
    if (hold is None or hold.account != selection.account or hold.move_id != selection.move_id
            or hold.percent != rule.when.percent):
        return NoActiveAutoHold()
    scope = HoldRuleScope(rule.group, rule.to, rule.when.measure)
    if isinstance(hold.rule, UnboundHoldRule):
        if scope.measure is not next_moves.QuotaMeasure.ALL_MODELS:
            return NoActiveAutoHold()
    elif hold.rule != scope:
        return NoActiveAutoHold()

    mode = rule.when.hold_mode
    if isinstance(mode, next_moves.FixedHold):
        if mode.minutes == 0 or hold.duration.source != mode:
            return NoActiveAutoHold()
    elif isinstance(hold.duration.source, next_moves.FixedHold):
        return NoActiveAutoHold()
    return replace(hold, rule=scope)


@dataclass(frozen=True)
class UnreadableNextMoveLog:
    reason: str


def read_auto_move_rules() -> tuple[AutoMoveRule | UnreadableNextMoveLog, ...]:
    try:
        return tuple(AutoMoveRule.from_entry(entry)
                     for entry in next_moves.read_next_moves() if isinstance(entry, next_moves.ClaudeGroupMove))
    except next_moves.NextMoveError as error:
        return (UnreadableNextMoveLog(str(error)),)


def state_root() -> Path:
    return Path.home() / ".local" / "state" / "accounts"


def _object(path: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads(path.read_text()))
    except FileNotFoundError:
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".watch-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            _ = output.write(json.dumps(value, sort_keys=True) + "\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _load_state() -> WatchState:
    held = _object(state_root() / "refusal_watch.json")
    result = WatchState(sessions={}, notices={})
    raw_sessions = held.get("sessions")
    if isinstance(raw_sessions, dict):
        for session_id, raw in cast(dict[str, object], raw_sessions).items():
            if isinstance(raw, dict):
                value = cast(dict[str, object], raw)
                if (all(isinstance(value.get(key), str) for key in ("entry_id", "move_id"))
                        and value.get("state") in ("requested", "cancelled", "continued", "waited", "no room", "retry", "group selected")):
                    result["sessions"][session_id] = cast(WatchedSession, cast(object, value))
    raw_notices = held.get("notices")
    if isinstance(raw_notices, dict):
        result["notices"] = {key: value for key, value in cast(dict[str, object], raw_notices).items() if isinstance(value, str)}
    raw_auto_notices = held.get("auto_move_notices")
    if isinstance(raw_auto_notices, dict):
        result["auto_move_notices"] = {key: value for key, value in cast(dict[str, object], raw_auto_notices).items()
                                       if isinstance(value, str)}
    raw_faults = held.get("move_fault_notices")
    if isinstance(raw_faults, dict):
        result["move_fault_notices"] = {key: value for key, value in cast(dict[str, object], raw_faults).items()
                                        if isinstance(value, str)}
    raw_holds = held.get("auto_move_holds")
    if isinstance(raw_holds, dict):
        holds: dict[str, HoldStarted] = {}
        for name, raw in cast(dict[str, object], raw_holds).items():
            if not isinstance(raw, dict):
                continue
            fields = cast(dict[str, object], raw)
            label, at = fields.get("account"), fields.get("at")
            move_id, percent = fields.get("move_id"), fields.get("percent")
            if (isinstance(label, str) and isinstance(at, str) and isinstance(move_id, str)
                    and isinstance(percent, (int, float)) and not isinstance(percent, bool)
                    and 0 <= percent <= 100 and math.isfinite(percent)):
                try:
                    holds[name] = HoldStarted(label, datetime.fromisoformat(at),
                                             move_id if move_id else accounts.NoGroupTransition(), float(percent),
                                             _decode_hold_duration(fields), _decode_hold_rule(fields))
                except ValueError:
                    continue
        result["auto_move_holds"] = holds
    return result


def _decode_hold_rule(fields: dict[str, object]) -> HoldRuleScope | UnboundHoldRule:
    group, target, measure = fields.get("group"), fields.get("target"), fields.get("measure")
    if group is None and target is None and measure is None:
        return UnboundHoldRule()
    if group not in accounts.CLAUDE_GROUPS or not isinstance(target, str) or not isinstance(measure, str):
        raise ValueError("invalid hold rule")
    return HoldRuleScope(group, target, next_moves.parse_quota_measure(measure))


def _decode_hold_duration(fields: dict[str, object]) -> next_moves.ResolvedHold:
    minutes, source = fields.get("minutes"), fields.get("source")
    if (not isinstance(minutes, (int, float)) or isinstance(minutes, bool)
            or minutes < 0 or not math.isfinite(minutes) or not isinstance(source, dict)):
        raise ValueError("invalid hold duration")
    details = cast(dict[str, object], source)
    kind = details.get("kind")
    if kind == "fixed":
        return next_moves.ResolvedHold(float(minutes), next_moves.FixedHold(float(minutes)))
    if kind == "no usable pace":
        return next_moves.ResolvedHold(float(minutes), next_moves.NoUsablePace())
    pace = details.get("points_per_hour")
    if (kind == "pace" and isinstance(pace, (int, float)) and not isinstance(pace, bool)
            and pace > 0 and math.isfinite(pace)):
        return next_moves.ResolvedHold(float(minutes), next_moves.PaceEstimate(float(pace)))
    raise ValueError("invalid hold source")


def _hold_document(hold: HoldStarted) -> HoldStartedDocument:
    source = hold.duration.source
    document = HoldStartedDocument(
        account=hold.account, at=hold.at.isoformat(),
        move_id=hold.move_id if isinstance(hold.move_id, str) else "", percent=hold.percent,
        minutes=hold.duration.minutes,
        source=({"kind": "pace", "points_per_hour": source.points_per_hour}
                if isinstance(source, next_moves.PaceEstimate) else
                {"kind": "no usable pace"} if isinstance(source, next_moves.NoUsablePace)
                else {"kind": "fixed"}),
    )
    if isinstance(hold.rule, HoldRuleScope):
        document.update(group=hold.rule.group, target=hold.rule.target, measure=hold.rule.measure.value)
    return document


def _state_document(state: WatchState) -> WatchStateDocument:
    document = WatchStateDocument(sessions=state["sessions"], notices=state["notices"])
    if "auto_move_notices" in state:
        document["auto_move_notices"] = state["auto_move_notices"]
    if "move_fault_notices" in state:
        document["move_fault_notices"] = state["move_fault_notices"]
    if "auto_move_holds" in state:
        document["auto_move_holds"] = {
            name: _hold_document(hold)
            for name, hold in state["auto_move_holds"].items()
        }
    return document


def _save_state(state: WatchState) -> None:
    _atomic_json(state_root() / "refusal_watch.json", _state_document(state))


def started_next_move_holds(entries: tuple[next_moves.NextMove, ...]) -> dict[str, next_moves.StartedHold] | next_moves.WatchStateUnreadable:
    """Read current heads' resolved holds without reacquiring the editor's watch lock."""
    if not entries:
        return {}
    try:
        state = _load_state()
    except (OSError, ValueError, OverflowError) as error:
        print(f"accounts: anomaly: cannot read started holds: {error}", file=sys.stderr)
        return {}
    holds = state.get("auto_move_holds", {})
    if not holds:
        return {}
    selected = accounts.group_accounts()
    heads: set[accounts.ClaudeGroup] = set()
    started: dict[str, next_moves.StartedHold] = {}
    for entry in entries:
        if not isinstance(entry, next_moves.ClaudeGroupMove) or entry.group in heads:
            continue
        heads.add(entry.group)
        if entry.id not in holds:
            continue
        hold = _current_saved_hold(holds, AutoMoveRule.from_entry(entry), _group_selection(selected, entry.group))
        if isinstance(hold, HoldStarted):
            started[entry.id] = next_moves.StartedHold(hold.at, hold.duration)
    return started


@contextmanager
def _watch_lock() -> Generator[None]:
    # The synchronization file does not initialize account state during a refused preparation.
    identity = hashlib.sha256(str(state_root()).encode()).hexdigest()
    lock = Path(tempfile.gettempdir()) / ("claude-refusal-watch-" + identity + ".lock")
    with lock.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


def _forget_head_notices(state: WatchState, entry_id: str) -> None:
    """A later block of the same entry sends its notices again."""
    _ = state.get("auto_move_notices", {}).pop(entry_id, None)
    _ = state.get("move_fault_notices", {}).pop(entry_id, None)


def _clear_queued_move_state(holds: set[str], notices: set[str]) -> None:
    if not holds and not notices:
        return
    state = _load_state()
    original = deepcopy(state)
    for entry_id in holds:
        _ = state.get("auto_move_holds", {}).pop(entry_id, None)
    for entry_id in notices:
        _forget_head_notices(state, entry_id)
    if state != original:
        _save_state(state)


@dataclass(frozen=True)
class LockedNextMoveEdit:
    """An edit that holds the watch and log locks through commit and cleanup."""

    before: tuple[next_moves.NextMove, ...]

    def commit(self, entries: tuple[next_moves.NextMove, ...]) -> None:
        heads: dict[next_moves.NextMoveGroup, str] = {}
        for entry in self.before:
            _ = heads.setdefault(entry.group, entry.id)
        new_heads: dict[next_moves.NextMoveGroup, str] = {}
        for entry in entries:
            _ = new_heads.setdefault(entry.group, entry.id)
        discarded = {entry.id for entry in self.before} - {entry.id for entry in entries}
        discarded.update(entry_id for group, entry_id in heads.items() if new_heads.get(group) != entry_id)
        prior_modes = {entry.id: entry.hold_mode for entry in self.before if isinstance(entry, next_moves.ClaudeGroupMove)}
        changed_modes = {entry.id for entry in entries if isinstance(entry, next_moves.ClaudeGroupMove)
                         and entry.id in prior_modes and prior_modes[entry.id] != entry.hold_mode}
        _clear_queued_move_state(discarded | changed_modes, discarded)
        if discarded:
            with quota_alert.state_file() as quota_state:
                for entry_id in discarded:
                    _ = quota_state.get("workers_move_notices", {}).pop(entry_id, None)
                for entry in self.before:
                    if isinstance(entry, next_moves.WorkersMove) and entry.id in discarded:
                        _ = quota_state.get("waiting_move_faults", {}).pop(entry.id, None)
        next_moves.write_next_moves(entries)

    def commit_rule_replacement(self, entries: tuple[next_moves.NextMove, ...], previous_id: str) -> None:
        # Publish the new ID before clearing the previous rule's state.
        next_moves.write_next_moves(entries)
        try:
            _clear_queued_move_state({previous_id}, {previous_id})
        except (OSError, ValueError):
            next_moves.write_next_moves(self.before)
            raise


@contextmanager
def editing_next_moves() -> Generator[LockedNextMoveEdit]:
    """Resolve edits under the watch lock, then the log lock."""
    with _watch_lock(), next_moves.next_moves_lock():
        yield LockedNextMoveEdit(next_moves.read_next_moves())


class TranscriptEntry(TypedDict, total=False):
    type: str
    isApiErrorMessage: bool
    error: str
    uuid: str
    timestamp: str
    message: object
    quotaLimits: object
    payload: object


@dataclass(frozen=True)
class NewestExchange:
    entry: TranscriptEntry


@dataclass(frozen=True)
class NoExchange:
    """The transcript has no readable exchange or turn start."""


def entries_newest_first(path: Path, chunk_bytes: int) -> Generator[dict[str, object]]:
    """Read decoded transcript entries from the end; an unreadable file ends the read."""
    try:
        with open_transcript(path) as source:
            position = source.seek(0, os.SEEK_END)
            pending = b""
            while position:
                size = min(position, chunk_bytes)
                position -= size
                _ = source.seek(position)
                lines = (source.read(size) + pending).split(b"\n")
                pending = lines[0] if position else b""
                for line in reversed(lines[1:] if position else lines):
                    value = transcript_fields(line)
                    if value is not None:
                        yield value
    except OSError:
        return


def _newest_exchange(path: Path, chunk_bytes: int) -> NewestExchange | NoExchange:
    """Read the newest exchange or turn start and ignore later bookkeeping."""
    for entry in entries_newest_first(path, chunk_bytes):
        if entry.get("type") in ("user", "assistant"):
            return NewestExchange(cast(TranscriptEntry, cast(object, entry)))
        payload = entry.get("payload")
        if isinstance(payload, dict):
            message = cast(dict[str, object], payload)
            if (entry.get("type") == "event_msg" and (message.get("type") in (
                    "user_message", "agent_message", "error", "task_started")
                    or message.get("type") == "task_complete" and isinstance(message.get("error"), dict)) or
                    entry.get("type") == "response_item" and message.get("type") == "message"
                    and message.get("role") in ("user", "assistant")):
                return NewestExchange(cast(TranscriptEntry, cast(object, entry)))
    return NoExchange()


SYNTHETIC_MODEL = "<synthetic>"


def entry_model_family(entry: Mapping[str, object], families: frozenset[str]) -> refusals.ModelFamily | refusals.UnknownFamily | None:
    """Name the model family of one real assistant entry; give None for any other entry.

    A real entry whose model is not in `families` has an unknown family.
    """
    if entry.get("type") != "assistant" or entry.get("isApiErrorMessage") is True:
        return None
    message = entry.get("message")
    model = cast(dict[str, object], message).get("model") if isinstance(message, dict) else None
    candidates = [candidate for candidate in (model, entry.get("requestedModel")) if isinstance(candidate, str)]
    if model == SYNTHETIC_MODEL or not candidates:
        return None
    return next((family for candidate in candidates
                 if isinstance(family := refusals.model_family(candidate, families), refusals.ModelFamily)),
                refusals.UNKNOWN_FAMILY)


def _session_family(path: Path, chunk_bytes: int, families: frozenset[str]) -> refusals.ModelFamily | refusals.UnknownFamily:
    """Name the family of the newest real assistant entry before the refusal, even when it is unknown."""
    for entry in entries_newest_first(path, chunk_bytes):
        if (family := entry_model_family(entry, families)) is not None:
            return family
    return refusals.UNKNOWN_FAMILY


class CodexTranscripts:
    """List each Codex folder once per report. Prefer plain files to archives."""

    def __init__(self) -> None:
        self.folders: dict[Path, dict[str, list[Path]]] = {}

    def paths(self, home: Path, identity: str) -> list[Path]:
        matches: list[Path] = []
        for folder in ("sessions", "archived_sessions"):
            root = (home / folder).resolve()
            if root not in self.folders:
                index: dict[str, list[Path]] = {}
                for path in transcript_paths(root):
                    index.setdefault(uncompressed_path(path).stem[-36:], []).append(path)
                self.folders[root] = index
            matches.extend(self.folders[root].get(identity, ()))
        return sorted(matches, key=lambda path: path.stat().st_mtime, reverse=True)


def transcript_refusal(session_id: str, *, config_dir: Path | None = None, screen_text: str = "",
                       codex: CodexTranscripts | None = None, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> TranscriptRefusal | NoSessionRefusal:
    """Read transcript evidence first. Use supplied pane text only without transcript evidence."""
    account_config = accounts.read_account_settings(account_config)
    root = config_dir if config_dir is not None else Path.home() / ".claude"
    try:
        paths = transcript_paths(root / "projects", "*/" + session_id + ".jsonl")
        if not paths and codex is not None and config_dir is not None:
            paths = codex.paths(config_dir, session_id)
        elif not paths:
            homes = [config_dir] if config_dir is not None else agent_accounts.codex_homes(agent_accounts.codex_home())
            paths = [path for home in homes for folder in ("sessions", "archived_sessions")
                     for path in transcript_paths(home / folder, f"**/*{session_id}.jsonl")]
    except OSError:
        paths = []
    return _transcript_refusal(paths, account_config.whole("transcript_chunk_bytes"), screen_text=screen_text)


def _refusal_time(entry_id: object, timestamp: object) -> datetime | None:
    if not isinstance(entry_id, str) or not entry_id or not isinstance(timestamp, str):
        return None
    try:
        at = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _text_window(text: str, codex_error: bool) -> refusals.KnownWindow | refusals.UnknownWindow:
    folded = text.casefold()
    return (refusals.KnownWindow("weekly") if "weekly limit" in folded or codex_error and "weekly" in folded else
            refusals.KnownWindow("five_hour") if CLAUDE_LIMIT_PHRASES[0] in folded or codex_error and (
                "5-hour" in folded or "five-hour" in folded) else refusals.UnknownWindow())


# The provider names a model family limit in text such as "You've reached your Fable limit."
FAMILY_LIMIT_TEXT = re.compile(r"reached your ([A-Za-z]+) limit")
OVERAGE_LIMIT = "seven_day_overage_included"
FAMILY_LIMIT_PREFIX = "seven_day_"


def _text_family(text: str, families: frozenset[str]) -> refusals.ModelFamily | refusals.UnknownFamily:
    found = FAMILY_LIMIT_TEXT.search(text)
    name = found[1].casefold() if found else ""
    return refusals.ModelFamily(name) if name in families else refusals.UNKNOWN_FAMILY


def _rate_limit_fields(entry: Mapping[str, object]) -> tuple[object, object]:
    """Read the limit type and reset from apiErrorParams.rate_limit_info, then from quotaLimits."""
    sources: list[dict[str, object]] = []
    params = entry.get("apiErrorParams")
    if isinstance(params, dict):
        info = cast(dict[str, object], params).get("rate_limit_info")
        if isinstance(info, dict):
            sources.append(cast(dict[str, object], info))
    quota = entry.get("quotaLimits")
    if isinstance(quota, dict):
        sources.append(cast(dict[str, object], quota))
    return (next((source["rateLimitType"] for source in sources if "rateLimitType" in source), None),
            next((source["resetsAt"] for source in sources if "resetsAt" in source), None))


def _limit_reset(raw_reset: object) -> refusals.KnownReset | refusals.NoResetKnown:
    try:
        if isinstance(raw_reset, (int, float)) and not isinstance(raw_reset, bool):
            return refusals.KnownReset(datetime.fromtimestamp(raw_reset, timezone.utc))
        if isinstance(raw_reset, str):
            parsed = datetime.fromisoformat(raw_reset)
            if parsed.tzinfo is not None:
                return refusals.KnownReset(parsed)
    except (ValueError, OverflowError, OSError):
        pass
    return refusals.NoResetKnown()


def claude_refusal_shape(entry: Mapping[str, object]) -> bool:
    """Tell whether one Claude transcript entry is a rate limit API error."""
    return entry.get("type") == "assistant" and entry.get("isApiErrorMessage") is True and entry.get("error") == "rate_limit"


def claude_entry_refusal(entry: Mapping[str, object],
                         session_family: Callable[[], refusals.ModelFamily | refusals.UnknownFamily],
                         families: frozenset[str]) -> TranscriptRefusal | NoSessionRefusal:
    """Read one Claude transcript entry as a refusal with its window, reset and model family scope.

    The family that the refusal text names wins; `session_family` gives the prior model's family as the fallback.
    Only a name in `families` is a family.
    """
    if not claude_refusal_shape(entry):
        return NoSessionRefusal()
    entry_id = entry.get("uuid")
    at = _refusal_time(entry_id, entry.get("timestamp"))
    if at is None or not isinstance(entry_id, str):
        return NoSessionRefusal()
    message = entry.get("message")
    content = cast(dict[str, object], message).get("content") if isinstance(message, dict) else ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(str(cast(dict[str, object], block).get("text", ""))
                         for block in cast(list[object], content) if isinstance(block, dict))
    else:
        text = ""
    window: refusals.RefusalWindow = _text_window(text, False)
    rate_type, raw_reset = _rate_limit_fields(entry)
    # The text describes the refused request; the prior model describes an earlier one.
    family = _text_family(text, families)
    if isinstance(family, refusals.UnknownFamily):
        family = session_family()
    scope: refusals.ModelFamily | refusals.AllModels = refusals.ALL_MODELS
    if rate_type == "five_hour":
        window = refusals.KnownWindow("five_hour")
    elif rate_type in ("weekly_scoped", "seven_day_fable") or re.search(r"\bfable limit\b", text, re.IGNORECASE):
        window = refusals.FableWeeklyWindow()
        scope = family = refusals.FABLE_FAMILY
    elif rate_type in ("seven_day", "weekly"):
        window = refusals.KnownWindow("weekly")
    elif rate_type == OVERAGE_LIMIT:
        window = refusals.KnownWindow("weekly")
        scope = family if isinstance(family, refusals.ModelFamily) else refusals.ALL_MODELS
    elif isinstance(rate_type, str) and rate_type.startswith(FAMILY_LIMIT_PREFIX):
        window = refusals.KnownWindow("weekly")
        suffix = rate_type.removeprefix(FAMILY_LIMIT_PREFIX).casefold()
        scope = refusals.ModelFamily(suffix) if suffix in families else refusals.ALL_MODELS
    return TranscriptRefusal(entry_id, RefusedAt(at), window, text, _limit_reset(raw_reset), scope, family)


def _transcript_refusal(paths: list[Path], chunk_bytes: int, *, screen_text: str = "") -> TranscriptRefusal | NoSessionRefusal:
    try:
        newest = max(paths, key=lambda path: path.stat().st_mtime) if paths else None
        latest = _newest_exchange(newest, chunk_bytes) if newest is not None else NoExchange()
    except OSError:
        newest, latest = None, NoExchange()
    if isinstance(latest, NewestExchange) and latest.entry.get("type") != "event_msg":
        source = newest
        entry = cast(Mapping[str, object], latest.entry)
        if not claude_refusal_shape(entry):
            return NoSessionRefusal()
        # Read the registry only for a refusal; most passes see none.
        families = refusals.claude_families()
        return claude_entry_refusal(entry,
            lambda: _session_family(source, chunk_bytes, families) if source is not None else refusals.UNKNOWN_FAMILY,
            families)
    if isinstance(latest, NoExchange):
        text = screen_text
        timestamp: object = datetime.now(timezone.utc).isoformat()
        entry_id = hashlib.sha256(text.encode()).hexdigest()
    else:
        entry = latest.entry
        timestamp = entry.get("timestamp")
        payload_value = entry.get("payload")
        if not isinstance(payload_value, dict):
            return NoSessionRefusal()
        payload = cast(dict[str, object], payload_value)
        error = payload.get("error")
        if payload.get("type") == "task_complete" and isinstance(error, dict):
            text = str(cast(dict[str, object], error).get("message", ""))
        elif payload.get("type") == "error":
            text = str(payload.get("message", ""))
        else:
            return NoSessionRefusal()
        entry_id = entry.get("uuid") or hashlib.sha256((str(timestamp or "") + text).encode()).hexdigest()
    if QUOTA_REFUSAL not in text.casefold():
        if not isinstance(latest, NoExchange) or not any(phrase in text.casefold() for phrase in CLAUDE_LIMIT_PHRASES):
            return NoSessionRefusal()
    at = _refusal_time(entry_id, timestamp)
    if at is None:
        return NoSessionRefusal()
    return TranscriptRefusal(entry_id, RefusedAt(at), _text_window(text, True), text)


def assumed_refusal(session_id: str) -> ProofRefusal | NoSessionRefusal:
    return _assumed_refusals.get().get(session_id, NoSessionRefusal())


def session_refusal(session_id: str, *, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> TranscriptRefusal | ProofRefusal | NoSessionRefusal:
    account_config = accounts.read_account_settings(account_config)
    assumed = assumed_refusal(session_id)
    return transcript_refusal(session_id, account_config=account_config) if isinstance(assumed, NoSessionRefusal) else assumed


def session_refusals(session_ids: list[str], *, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> dict[str, TranscriptRefusal | ProofRefusal | NoSessionRefusal]:
    """Find transcripts for this pass without a persistent cache."""
    account_config = accounts.read_account_settings(account_config)
    detected: dict[str, TranscriptRefusal | ProofRefusal | NoSessionRefusal] = {
        session_id: assumed_refusal(session_id) for session_id in session_ids}
    wanted = {session_id + ".jsonl": session_id for session_id, refusal in detected.items()
              if isinstance(refusal, NoSessionRefusal)}
    if not wanted:
        return detected
    paths: dict[str, list[Path]] = {session_id: [] for session_id in wanted.values()}
    # Keep the index within this pass. New transcripts and exchanges are read next pass.
    try:
        with os.scandir(Path.home() / ".claude/projects") as projects:
            for project in projects:
                try:
                    if not project.is_dir():
                        continue
                    transcripts = transcript_paths(Path(project.path), "*.jsonl")
                except OSError:
                    transcripts = []
                if not transcripts:
                    # A project can permit known-file reads without directory listing.
                    for name, session_id in wanted.items():
                        try:
                            paths[session_id].extend(transcript_paths(Path(project.path), name))
                        except OSError:
                            continue
                for transcript in transcripts:
                    name = uncompressed_path(transcript).name
                    if name in wanted:
                        paths[wanted[name]].append(transcript)
    except OSError:
        pass
    chunk_bytes = account_config.whole("transcript_chunk_bytes")
    for session_id, candidates in paths.items():
        detected[session_id] = _transcript_refusal(candidates, chunk_bytes)
    return detected


def clear_assumed(session_id: str) -> None:
    _ = _assumed_refusals.set({key: value for key, value in _assumed_refusals.get().items() if key != session_id})


def cancelled(session_id: str, *, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> None:
    """Suppress this unchanged refusal, including after its assumption is removed."""
    account_config = accounts.read_account_settings(account_config)
    try:
        refusal = session_refusal(session_id, account_config=account_config)
    except (OSError, ValueError):
        # Cancellation must also remove an incomplete live-proof file.
        clear_assumed(session_id)
        refusal = transcript_refusal(session_id, account_config=account_config)
    if isinstance(refusal, NoSessionRefusal):
        clear_assumed(session_id)
        return
    with _watch_lock():
        state = _load_state()
        state["sessions"][session_id] = WatchedSession(entry_id=refusal.entry_id, state="cancelled", move_id="")
        # An assumption can cover a real transcript refusal; neither may retrigger cancellation.
        transcript = transcript_refusal(session_id, account_config=account_config)
        if isinstance(transcript, TranscriptRefusal):
            state["sessions"][session_id] = WatchedSession(entry_id=transcript.entry_id, state="cancelled", move_id="")
        _save_state(state)
        clear_assumed(session_id)


NO_SESSION_FILTER: frozenset[str] = frozenset()
NO_MOVED_GROUPS: frozenset[accounts.ClaudeGroup] = frozenset()


@dataclass(frozen=True)
class NoSessionObservation:
    """No earlier report can prove that completion work is unchanged."""


@dataclass(frozen=True)
class ReportSessionIdentities:
    identities: frozenset[tuple[str, int, str]]


_report_sessions: ContextVar[NoSessionObservation | ReportSessionIdentities] = ContextVar(
    "refusal_report_sessions", default=NoSessionObservation())


def _session_identities() -> ReportSessionIdentities:
    return ReportSessionIdentities(frozenset((row["sessionId"], row["pid"], row.get("procStart", ""))
                                           for row in sessions.live_sessions()))


@contextmanager
def session_observation() -> Generator[None]:
    """Capture registry identities before the timer's first report scan."""
    token = _report_sessions.set(_session_identities())
    try:
        yield
    finally:
        _report_sessions.reset(token)


@herdr.process_action()
def _action_group_members() -> dict[accounts.ClaudeGroup, list[accounts.LiveGroupMember]]:
    """Read members fresh before refusal, queued or committed group moves."""
    return accounts.live_group_members()


class RefusalOwner(TypedDict):
    session_id: str
    name: str
    config_dir: str
    pid: int
    proc_start: str


@herdr.process_action()
def live_owners(*, only: frozenset[str] = NO_SESSION_FILTER,
                workers: dict[str, RefusalOwner] | None = None) -> list[RefusalOwner]:
    registry = sessions.read_registry()
    home_state = account.home_account_state()
    attributed: list[tuple[str, Path, sessions.RegistryObservation]] = []
    for observation in sorted(registry.entries, key=lambda item: item.record["updatedAt"], reverse=True):
        session = observation.record
        if (only and session["sessionId"] not in only) or not sessions.live_session(session):
            continue
        try:
            setting = account.process_account_directory(account.process_config_dir(session["pid"]), home_state=home_state)
            if not isinstance(setting, account.ConfiguredClaudeFolder):
                continue
            directory = setting.path
            if directory == accounts.main_config_dir():
                identity = home_state.account if isinstance(home_state, account.LegacyHomeLogin) else None
            else:
                identity = account.claude_account(directory)
        except (OSError, UnicodeError, ValueError, TypeError):
            continue
        if identity is not None:
            attributed.append((identity.login, directory, observation))
    if not attributed:
        return []

    membership = staff.snapshot()
    retired = {identity for row in membership.rows if isinstance(row.worktree, staff.RemovedWorktree)
               for identity in (str(row.id), str(row.current_session))}
    owners: dict[str, RefusalOwner] = {}
    for _, directory, observation in sorted(attributed, key=lambda item: item[0]):
        session = observation.record
        session_id = session["sessionId"]
        proc_start = session.get("procStart")
        if session_id in retired or not proc_start:
            continue
        row = membership.by_current_session(session_id)
        if row is not None and is_test_kind(row.kind):
            continue
        worker = (row.kind == "worker" if row is not None and row.kind != "session"
                  else observation.details.get("kind") == "bg")
        owner = RefusalOwner(session_id=session_id, name=row.name if row is not None else "",
                             config_dir=str(directory), pid=session["pid"], proc_start=proc_start)
        if not worker:
            owners[session_id] = owner
        elif workers is not None and row is not None and row.kind == "worker" and not staff.is_paused_or_exited(row):
            workers[session_id] = owner
    return list(owners.values())


def _notify_no_room(text: str, now: datetime, *, left_out: str = "") -> bool:
    """Tell each recipient. The left-out address gets alert 82 for the same event."""
    jobs = [quota_alert.Job("", recipient.address, recipient.message(text), "refusal")
            for recipient in quota_alert.recipients(quota_alert.load_config(), left_out or None)]
    return bool(left_out and not jobs) or quota_alert.deliver_notice(jobs, now.isoformat())


def _notify_other_family_refusal(state: WatchState, session_id: str, entry_id: str, text: str, now: datetime) -> bool:
    key = f"group-family:{session_id}:{entry_id}"
    if key in state["notices"]:
        return False
    try:
        record = staff.local_snapshot()
    except staff.StaffUnreadable:
        return False
    member = record.by_member_reference(session_id)
    parent = record.parent_of(member) if member is not None else None
    if parent is None:
        return False
    if not quota_alert.deliver_notice([quota_alert.Job(key, f"staff:{parent.id}", text, "refusal")], now.isoformat()):
        return False
    state["notices"][key] = "sent"
    _save_state(state)
    return True


def _blocked_head_line(rule: AutoMoveRule, reason: BlockedHeadReason) -> str:
    return blocked_next_move_line(rule.group, rule.to, rule.entry_id, reason)


GroupMembers = Mapping[accounts.ClaudeGroup, list[accounts.LiveGroupMember]]
NO_GROUP_MEMBERS: GroupMembers = {}


def _sessions_on_account(members: Iterable[accounts.LiveGroupMember], account_label: str) -> tuple[str, ...]:
    return tuple(member.name or member.session_id for member in members
                 if accounts.claude_config_label(member.config_dir) == account_label)


def _blocked_head_fault(rule: AutoMoveRule, account_label: str, targets: tuple[str, ...], cause: str,
                        members: GroupMembers, *, happened: str = "the queued move did not start.") -> move_faults.MoveFault:
    names = _sessions_on_account(members.get(rule.group, ()), account_label)
    return _queue_fault(rule.group, account_label, targets, cause, names, happened)


def _queue_fault(group: str, account_label: str, targets: tuple[str, ...], cause: str,
                 names: tuple[str, ...] = (), happened: str = "the queued move did not start.") -> move_faults.MoveFault:
    return move_faults.MoveFault(
        happened, cause, f"Start the move by hand: accounts.py move {group} <claudeN>",
        group=group, accounts_to_leave=(account_label,), next_account=", ".join(targets), sessions=names)


def _target_cause(target: str, reason: BlockedHeadReason) -> str:
    if isinstance(reason, TargetReadingUnavailable):
        return target + type(reason).__name__
    if isinstance(reason, TargetPreparationRefused) and reason.quota_summary:
        reason = TargetPreparationRefused(reason.quota_summary)
    return target + blocked_next_move_reason_key(reason)


def _fault_cause(blocked: Iterable[tuple[AutoMoveRule, BlockedHeadReason]]) -> str:
    return "|".join(_target_cause(rule.to, reason) for rule, reason in blocked)


def workers_move_fault(source: str, target: str, entry_id: str, reason: BlockedHeadReason, happened: str) -> str:
    """Return the duty address to omit from the ordinary notice."""
    cause = _target_cause(target, reason)
    if not _quota_check_sent(entry_id, cause):
        line = blocked_next_move_line("workers", target, entry_id, reason)
        fault = _queue_fault("workers", source, (target,), line, happened=happened)
        if move_faults.send(fault, _fault_key(entry_id, cause)):
            with quota_alert.state_file() as state:
                state.setdefault("waiting_move_faults", {})[entry_id] = cause
    return move_faults.receiver()


def _fault_key(entry_id: str, cause: str) -> str:
    return f"move-fault:{entry_id}:{cause}"


def _waiting_move_cause(entry: next_moves.ClaudeGroupMove, account_label: str, problem: str, now: datetime) -> str:
    """The cause of a blocked move for alert 82. It is empty when this watch acts on the move now or already sent the cause."""
    account_config = accounts.read_account_settings()
    rule = AutoMoveRule.from_entry(entry)
    selection = _read_group_selection(rule.group)
    state = _load_state()
    try:
        check = _check_auto_move(rule, selection, now, _current_saved_hold(state.get("auto_move_holds", {}), rule, selection),
                                 now, account_config, dry_run=True, moved_groups=NO_MOVED_GROUPS,
                                 source_readings=_READ_LOCAL_AUTO_MOVE_SOURCES, weekly_limit=False)
        # A due move that falls back to the present account leaves the queue with no other notice.
        falls_back = isinstance(check.action, AutoMoveTargetSelected) and selection.account != rule.to
        if not isinstance(check.action, AutoMoveNotDue) and not falls_back:
            return ""
        if account_label in rule.fallback_targets:
            # The targets before the present account are the cause.
            before = rule.fallback_targets[:rule.fallback_targets.index(account_label)]
            rule = replace(rule, fallback_targets=before)
        chosen = _choose_auto_move_target(rule, account_label, now, account_config, dry_run=True)
    except refusals.RefusalsError:
        chosen = rule
    cause = _fault_cause(chosen.reasons if isinstance(chosen, BlockedAutoMoveTargets)
                         else ((rule, TargetAccountUnavailable(problem)),))
    return "" if state.get("move_fault_notices", {}).get(entry.id) == cause else cause


def send_waiting_move_faults(notes: Iterable[quota_alert.AgentNote], now: datetime) -> list[str]:
    """Send alert 82 for the queued moves of these accounts that cannot run or that nobody can check.

    It leaves out the moves that this watch reports now. Each cause goes out once for an entry or an account.
    A failed send stays due until the next pass.
    """
    lines: list[str] = []
    for note in notes:
        try:
            coverage = quota_alert.queued_move_coverage(note, now)
            lines += _send_history_fault(note, coverage.unknown_groups)
            for move in coverage.blocked:
                cause = _waiting_move_cause(move.entry, note.label, move.problem, now)
                if not cause or _quota_check_sent(move.entry.id, cause):
                    continue
                rule = AutoMoveRule.from_entry(move.entry)
                try:
                    members: GroupMembers = accounts.live_group_members()
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                    print(f"{rule.group}: cannot read the sessions for the move fault: {error}", file=sys.stderr)
                    members = NO_GROUP_MEMBERS
                trigger = next_moves.format_next_move_trigger(move.entry)
                fault = _blocked_head_fault(rule, note.label, (rule.to, *rule.fallback_targets),
                                            f"{move.problem}. The trigger of the move is {trigger}.", members,
                                            happened="the queued move cannot run.")
                sent = move_faults.send(fault, _fault_key(rule.entry_id, cause))
                if sent:
                    queued = {entry.id for entry in next_moves.read_next_moves()}
                    with quota_alert.state_file() as state:
                        kept = {entry_id: saved for entry_id, saved in state.get("waiting_move_faults", {}).items()
                                if entry_id in queued or entry_id.startswith(quota_alert.MOVE_HISTORY_FAULT)}
                        state["waiting_move_faults"] = {**kept, rule.entry_id: cause}
                lines.append(f"quota move fault {note.label}: {move.problem}: {'sent' if sent else 'not delivered'}")
        except (OSError, RuntimeError, ValueError) as error:
            lines.append(f"quota move fault {note.label}: {' '.join(str(error).splitlines())}")
    return lines


def _down_after_move(row: moves.MoveMemberProgress, batch_id: str, record: staff.StaffSnapshot) -> bool:
    """Tell if this session must run, but does not run since its move.

    The saved move request of the session proves that this move took it. A later move saves its own request.
    """
    identity, family, member = row.member.reference, "claude", None
    if row.kind is moves.MoveMemberKind.STAFF:
        member = record.by_id(staff.StaffId(identity))
        if member is None or is_test_kind(member.kind) or staff.is_paused_or_exited(member):
            return False
        identity, family = str(member.current_session), models_registry.conversation_family(member)
    request = moves.read_latest_request(identity)
    if not isinstance(request, moves.LatestMoveRequest) or request.request_id != batch_id:
        return False
    if member is not None and base_kind(member.kind) == "worker" and not member.is_document_worker:
        from scripts.direct import progress_history
        from scripts.herdr import worker_panes

        # A worker with no task does not run until its next task.
        run = worker_panes.worker_run(member, record=record)
        if isinstance(progress_history.active_dispatch(member.id, run, record=record), progress_history.NoActiveDispatch):
            return False
    if family == "codex":
        return isinstance(herdr.read_conversation(identity, "codex"), herdr.StoppedConversation)
    return isinstance(sessions.session_liveness(identity), sessions.SessionNotLive)


def _user_stopped(progress: moves.MoveProgress) -> bool:
    """Read the stop request too. A move program that died did not save the stop in its record."""
    group = moves.claude_move_group(progress.group)
    return (progress.stop_requested or progress.stopped is not None
            or (group is not None and moves.group_stop_request(group, progress.batch_id, progress.selection_id) is not None))


def _ended_move_fault(progress: moves.MoveProgress, rows: Iterable[moves.MoveMemberProgress],
                      record: staff.StaffSnapshot) -> list[str]:
    """Send alert 82 for the sessions of one move that stay down. An error in one row does not hide the others."""
    if _user_stopped(progress):
        return []
    lines: list[str] = []
    down: list[moves.MoveMemberProgress] = []
    for row in rows:
        try:
            if _down_after_move(row, progress.batch_id, record):
                down.append(row)
        except ENDED_MOVE_ERRORS as error:
            lines.append(f"{progress.group}: ended move: {row.member.name}: {' '.join(str(error).splitlines())}")
    if not down:
        return lines
    names = tuple(sorted(row.member.name or "unnamed session" for row in down))
    sent = move_faults.send(move_faults.MoveFault(
        "the move program ended, and these sessions do not run.", moves.MOVE_ENDED_REASON,
        f"Retry pending moves on {local_machine()} with `{moves.RETRY_COMMAND}`.", group=progress.group,
        accounts_to_leave=tuple(sorted({row.source_account for row in down if row.source_account})),
        next_account=progress.target if isinstance(progress.target, str) else "", sessions=names),
        f"ended-move:{progress.batch_id}")
    return [*lines, f"{progress.group}: the move program ended; {', '.join(names)}: "
            + ("alert 82 sent" if sent else "alert 82 not delivered")]


def send_ended_move_faults() -> list[str]:
    """Send alert 82 for the sessions that stay down because the program of their move ended.

    That program sends its own alert at its end, so only a later pass can report that it died.
    An error in one move does not stop the alert of another move.
    """
    lines: list[str] = []
    history = moves.read_move_progress()
    ended = [progress for progress in history if not progress.machine
             and any(isinstance(row.state, moves.MemberMoveFailed)
                     and row.state.failure_kind is moves.MoveFailureKind.MOVE_ENDED for row in progress.members)]
    if not ended:
        return lines
    # This check leaves out a row that another operation or a restart holds, and a row that a later move moved.
    checks = moves.local_move_retry_checks(history, (), {progress.batch_id for progress in ended})
    record = staff.initial_snapshot()
    for progress in ended:
        rows = [row for row in progress.members
                if isinstance(checks.get((progress.batch_id, row.member.reference)), moves.MoveRetryAllowed)]
        try:
            lines += _ended_move_fault(progress, rows, record)
        except ENDED_MOVE_ERRORS as error:
            lines.append(f"{progress.group}: ended move: {' '.join(str(error).splitlines())}")
    return lines


def _send_history_fault(note: quota_alert.AgentNote, groups: tuple[accounts.ClaudeGroup, ...]) -> list[str]:
    """Send alert 82 once for these groups while the move history cannot tell if their queue entries are used.

    No groups means that there is no such fault. The quota check removes the record when the history can be read.
    """
    fault_id, cause = f"{quota_alert.MOVE_HISTORY_FAULT}{note.label}", f"unreadable:{','.join(groups)}"
    if not groups or _quota_check_sent(fault_id, cause):
        return []
    problem = quota_alert.MOVE_HISTORY_UNAVAILABLE
    journal = role_map.groups_file().with_name("roles.jsonl")
    sent = move_faults.send(move_faults.MoveFault(
        "the queued moves of a low account cannot be checked.",
        f"{problem}. {note.label} has {quota_alert.percent(note, whole=True)} left.",
        f"Repair the move history {journal}. Then check the next move of each group.",
        group=", ".join(groups), accounts_to_leave=(note.label,)), _fault_key(fault_id, cause))
    if sent:
        with quota_alert.state_file() as state:
            state.setdefault("waiting_move_faults", {})[fault_id] = cause
    return [f"quota move fault {note.label}: {problem}: {'sent' if sent else 'not delivered'}"]


def _quota_check_sent(entry_id: str, cause: str) -> bool:
    """Tell if the quota check sent alert 82 for this cause before the move was due."""
    with quota_alert.state_file() as state:
        return state.get("waiting_move_faults", {}).get(entry_id) == cause


def _record_blocked_head(state: WatchState, rule: AutoMoveRule, reason: BlockedHeadReason,
                         now: datetime, dry_run: bool, *, account_label: str, members: GroupMembers = NO_GROUP_MEMBERS,
                         fault_only: bool = False,
                         other_targets: tuple[tuple[AutoMoveRule, BlockedHeadReason], ...] = ()) -> str:
    """Send alert 82 and the notice of recipients once for each entry and reason. Each one keeps its own record.

    With `fault_only`, only alert 82 goes out.
    """
    blocked = ((rule, reason), *other_targets)
    line = "; ".join(_blocked_head_line(candidate, cause) for candidate, cause in blocked)
    if dry_run:
        return line
    fingerprint = "|".join(candidate.to + blocked_next_move_reason_key(cause) for candidate, cause in blocked) if other_targets else blocked_next_move_reason_key(reason)
    fault_cause = _fault_cause(blocked)
    faults = state.setdefault("move_fault_notices", {})
    records = [(faults, fault_cause)]
    if not fault_only:
        records.append((state.setdefault("auto_move_notices", {}), fingerprint))
    due = [(record, value) for record, value in records if record.get(rule.entry_id) != value]
    if not due:
        return line
    for record, _value in due:
        _ = record.pop(rule.entry_id, None)
    head = next((entry for entry in next_moves.read_next_moves() if entry.group == rule.group), None)
    if not (isinstance(head, next_moves.ClaudeGroupMove) and head.id == rule.entry_id and head.to == rule.to
            and head.fallback_targets == rule.fallback_targets):
        return line
    for record, value in due:
        if record is faults:
            fault = _blocked_head_fault(rule, account_label, tuple(candidate.to for candidate, _ in blocked), line, members)
            sent = _quota_check_sent(rule.entry_id, value) or move_faults.send(fault, _fault_key(rule.entry_id, value))
        elif other_targets:
            sent = _notify_no_room(line, now, left_out=move_faults.receiver())
        else:
            sent = notify_blocked_next_move(rule.group, rule.to, rule.entry_id, reason, now, left_out=move_faults.receiver())
        if sent:
            record[rule.entry_id] = value
    return line


def _first_refusal(held: FirstRefusalObservation) -> refusals.AccountRefusal:
    window = refusals.refusal_window(held["window"])
    reset = refusals.KnownReset(datetime.fromisoformat(held["reset"])) if "reset" in held else refusals.NoResetKnown()
    family = refusals.ModelFamily(held["family"]) if "family" in held else refusals.ALL_MODELS
    return refusals.AccountRefusal("claude", held["login"], window, reset, datetime.fromisoformat(held["at"]), family)


def _observe_refusal(state: WatchState, session_id: str, refusal: TranscriptRefusal | ProofRefusal,
                     login: str, now: datetime, stale_after: timedelta, *, dry_run: bool) -> refusals.AccountRefusal:
    previous = state["sessions"].get(session_id)
    if previous and previous["entry_id"] == refusal.entry_id and "refusal" in previous:
        return _first_refusal(previous["refusal"])
    reading = refusals.stored_reading_with_age("claude", login, now, stale_after)
    window = _refusal_window(refusal.window, reading, refusal.refused_at.at)
    reset = refusal.reset
    if (isinstance(reset, refusals.NoResetKnown) and isinstance(window, refusals.KnownWindow)
            and isinstance(refusal.family, refusals.AllModels)
            and isinstance(reading, (refusals.FreshReading, refusals.StaleReading))):
        value = reading.weekly if window.name == "weekly" else reading.five_hour
        if isinstance(value, refusals.ReadingWindow):
            reset = value.reset
    observed = refusals.AccountRefusal("claude", login, window, reset, refusal.refused_at.at, refusal.family)
    if not dry_run:
        observation = FirstRefusalObservation(login=login, window=refusals.window_name(window), at=observed.at.isoformat())
        if isinstance(reset, refusals.KnownReset):
            observation["reset"] = reset.at.isoformat()
        if isinstance(refusal.family, refusals.ModelFamily):
            observation["family"] = refusal.family.name
        if not previous or previous["entry_id"] != refusal.entry_id:
            if isinstance(refusal, TranscriptRefusal):
                refusals.write_refusal(observed)
            _set_transition(state, session_id, refusal.entry_id, "retry", "")
        state["sessions"][session_id]["refusal"] = observation
        _save_state(state)
    return observed


def _set_transition(state: WatchState, session_id: str, entry_id: str, transition: WatchTransition, move_id: str) -> None:
    previous = state["sessions"].get(session_id)
    current = WatchedSession(entry_id=entry_id, state=transition, move_id=move_id)
    if previous and previous["entry_id"] == entry_id and "refusal" in previous:
        current["refusal"] = previous["refusal"]
    state["sessions"][session_id] = current


CONTINUATION_HELD = frozenset(("kept", "queued", "replaced"))
# A continue key lives at most one weekly window; send.py skips a resend inside it.
CONTINUATION_REPEAT_MINUTES = int(WEEK.total_seconds() // 60)


def _continue_session(session_id: str, entry_id: str) -> ContinuationDelivered | ContinuationNotDelivered:
    # Shutdown imports this watcher for its hold and cancellation; resolve its delivery boundary at use.
    messenger = cast(LiveSessionMessenger, cast(object, import_module("scripts.agents.restart_support")))
    key = f"quota-continue-{session_id}-{entry_id}"
    try:
        delivery = messenger.send_message(f"session:{session_id}", "Quota wait ended", "Continue where you stopped.",
            key=key, repeat_minutes=CONTINUATION_REPEAT_MINUTES)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        return ContinuationNotDelivered(str(error).splitlines()[0] if str(error) else type(error).__name__)
    from scripts.message import send as message_send

    # A kept, queued or replaced send waits in the message service and reaches the session later.
    # send.py skips this key only after a sent or kept copy, so that skip is no reason to send again.
    if (messenger.message_was_delivered(delivery) or delivery["kind"] in CONTINUATION_HELD
            or delivery["kind"] == "window skipped" and message_send.is_key_window_skip(delivery.get("reason", ""), key)):
        return ContinuationDelivered()
    return ContinuationNotDelivered((delivery.get("reason", "send not delivered").splitlines() or ["queued"])[0])


def _continue_wait(state: WatchState, session_id: str, name: str, previous: WatchedSession, *, dry_run: bool) -> str:
    if dry_run:
        return f"{name}: refused; continue on its current account"
    delivery = _continue_session(session_id, previous["entry_id"])
    if isinstance(delivery, ContinuationNotDelivered):
        return f"{name}: continuation not delivered: {delivery.reason}"
    clear_assumed(session_id)
    _set_transition(state, session_id, previous["entry_id"], "continued", previous["move_id"])
    _save_state(state)
    return f"{name}: continued on its current account"


def _reading_values_fingerprint() -> str:
    values: dict[str, dict[str, object]] = {}
    for identity, reading in usage_store.load().items():
        values[identity] = {}
        for name, window in (("weekly", reading.get("weekly")), ("five_hour", reading.get("five_hour")),
                             ("weekly_fable", reading.get("weekly_fable"))):
            if window is not None:
                values[identity][name] = {"left": window["left"], "resets": window["resets"]}
        if "credits" in reading:
            values[identity]["credits"] = reading["credits"]["balance"]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _latest_claude_requests(entries: list[moves.MoveEntry]) -> dict[str, tuple[datetime, moves.RecordedMoveRequest]]:
    latest: dict[str, tuple[datetime, moves.RecordedMoveRequest]] = {}
    for entry in entries:
        if entry["kind"] != "requested" or entry["tool"] != "claude":
            continue
        identity = entry["subject"].split(": ", 1)[0]
        at = datetime.fromisoformat(entry["at"])
        previous = latest.get(identity)
        if previous is None or at >= previous[0]:
            latest[identity] = at, entry
    return latest


def _newer_by_hand_move(latest: tuple[datetime, moves.RecordedMoveRequest] | None,
                       target: str, selected_at: datetime | None) -> bool:
    if latest is None:
        return False
    at, request = latest
    destination = request["to"]
    return (request.get("cause") == "by hand" and request.get("scope", "session") == "session"
            and isinstance(destination, str) and destination != target
            and (selected_at is None or at > selected_at))


def _stays_on_its_account(session: accounts.LiveGroupMember, latest: dict[str, tuple[datetime, moves.RecordedMoveRequest]],
                          target: str, selected_at: datetime | None) -> bool:
    """A newer move by hand or a current pin keeps a session on another account than its group."""
    if _newer_by_hand_move(latest.get(session.session_id), target, selected_at):
        return True
    if not session.staff_id:
        return False
    try:
        pin = moves.member_pin(staff.StaffId(session.staff_id), session.group, test_member=False)
    except (OSError, ValueError, subprocess.SubprocessError):
        # The next pass reads the pin again.
        return True
    return isinstance(pin, NumberedAccountLabel) and pin.label != target


RefusedGroup = list[tuple[RefusalOwner, TranscriptRefusal | ProofRefusal, refusals.AccountRefusal]]


def _no_room_fault(state: WatchState, group_name: str, source: str, selected_by: str,
                   group: RefusedGroup, text: str, names: tuple[str, ...]) -> None:
    key = f"move-fault:{group_name}"
    windows = sorted({refusals.window_name(refused.window) for _, _, refused in group})
    cause = ":".join((source, selected_by, *windows))
    if state["notices"].get(key) == cause:
        return
    _ = state["notices"].pop(key, None)
    fault = move_faults.MoveFault(
        "a refused group did not move.", text,
        f"When an account has quota, start the move by hand: accounts.py move {group_name} <claudeN>",
        group=group_name, accounts_to_leave=(source,), sessions=names)
    if move_faults.send(fault, f"{key}:{cause}"):
        state["notices"][key] = cause


def _journaled_waits(other_owners: Iterable[RefusalOwner], detected: SessionRefusals, state: WatchState,
                     entries: list[moves.MoveEntry], dry_run: bool) -> dict[str, moves.WaitedMove]:
    journaled_waits: dict[str, moves.WaitedMove] = {}
    for session in other_owners:
        session_id = session["session_id"]
        refusal = detected[session_id]
        previous = state["sessions"].get(session_id)
        if (isinstance(refusal, NoSessionRefusal) or not previous or previous["entry_id"] != refusal.entry_id
                or previous["state"] not in ("retry", "no room", "waited")):
            continue
        wait_reset = refusal.reset
        if isinstance(wait_reset, refusals.NoResetKnown) and "refusal" in previous and "reset" in previous["refusal"]:
            wait_reset = refusals.KnownReset(datetime.fromisoformat(previous["refusal"]["reset"]))
        if not isinstance(wait_reset, refusals.KnownReset):
            continue
        journaled_wait = next((entry for entry in entries if entry["tool"] == "claude"
            and entry["kind"] == "waited" and entry["subject"].split(": ", 1)[0] == session_id
            and entry["reset"] == wait_reset.at.isoformat()
            and datetime.fromisoformat(entry["at"]) >= refusal.refused_at.at), None)
        if journaled_wait is not None:
            journaled_waits[session_id] = journaled_wait
            if previous["state"] in ("retry", "no room") and not dry_run:
                # Restore the saved wait before destination preparation can block its continuation.
                _set_transition(state, session_id, refusal.entry_id, "waited", journaled_wait["move_id"])
    return journaled_waits


def _wait_for_reset(session: RefusalOwner, refusal: TranscriptRefusal | ProofRefusal, window: refusals.RefusalWindow,
                    reset: refusals.KnownReset | refusals.NoResetKnown, state: WatchState, now: datetime,
                    reset_wait: timedelta, lines: list[str], *, pending_head: bool, journaled: bool, dry_run: bool) -> bool:
    if not isinstance(reset, refusals.KnownReset) or not (pending_head
            or isinstance(window, refusals.KnownWindow) and window.name == "five_hour"
            and timedelta(0) < reset.at - now < reset_wait):
        return pending_head
    lines.append(f"{session['name']}: refused; wait until {reset.at.astimezone(refusal_zone()).isoformat()}")
    if not dry_run and not journaled:
        move_id = uuid4().hex
        moves.append_move(moves.WaitedMove(kind="waited", at=now.isoformat(), tool="claude",
            subject=session["session_id"] + ": " + session["name"], move_id=move_id,
            window=refusals.window_name(window), reset=reset.at.isoformat()))
        _set_transition(state, session["session_id"], refusal.entry_id, "waited", move_id)
    return True


def _refused_before_start(owner: RefusalOwner, refusal: TranscriptRefusal | ProofRefusal | NoSessionRefusal) -> bool:
    """A restarted process keeps the old refusal in its transcript."""
    if not isinstance(refusal, TranscriptRefusal):
        return False
    started = accounts.session_started_at(owner["pid"], owner["proc_start"])
    return isinstance(started, accounts.NoRunningSessionStart) or refusal.refused_at.at < started


def _request_refused_workers(workers: dict[str, RefusalOwner], detected: SessionRefusals, state: WatchState,
                             entries: list[moves.MoveEntry], now: datetime, stale_after: timedelta,
                             reset_wait: timedelta, dry_run: bool) -> list[str]:
    """Save one request for the quota pass. Only a live worker on the current route can trigger it."""
    if not role_map.is_role_map_host():
        return []
    route = role_map.read_role_map().workers_claude
    if not workers or not isinstance(route, role_map.NamedWorkersClaudeAccount) or route.until <= now:
        _ = state["notices"].pop("move-fault:workers", None)
        return []
    source = route.label
    changes = [move.started for move in moves.read_move_progress() if move.group == "workers"
               and move.scope == moves.MoveScope.GROUP and move.target == source and not move.machine]
    confirmed = {row["move_id"] for row in entries if row["kind"] == "confirmed"}
    changes.extend(datetime.fromisoformat(row["at"]) for row in entries if row["kind"] == "requested"
                   and row["subject"] == "workers" and row["to"] == source and row["move_id"] in confirmed)
    changed = max(changes, default=datetime.min.replace(tzinfo=timezone.utc))
    family = accounts.group_family("workers")
    directory = accounts.account_dir(source)
    login = accounts.claude_login(directory)
    lines: list[str] = []
    group: RefusedGroup = []
    waiting = False
    for identity, worker in workers.items():
        event = detected[identity]
        if Path(worker["config_dir"]) != directory:
            continue
        if isinstance(event, NoSessionRefusal):
            # The continuation is still due even if the refusal left the transcript.
            waiting = True
            continue
        if not isinstance(event, TranscriptRefusal):
            continue
        if not changed < event.refused_at.at <= now:
            continue
        waits = _journaled_waits((worker,), detected, state, entries, dry_run)
        observed = _observe_refusal(state, identity, event, login, now, stale_after, dry_run=dry_run)
        if observed.login.casefold() != login.casefold() or not refusals.applies_to_family(observed.family, family):
            continue
        previous = state["sessions"].get(identity)
        if previous and previous["entry_id"] == event.entry_id and previous["state"] == "waited":
            waiting = True
            if any(row["kind"] == "waited" and row["move_id"] == previous["move_id"]
                   and datetime.fromisoformat(row["reset"]) <= now for row in entries):
                lines.append(_continue_wait(state, identity, worker["name"], previous, dry_run=dry_run))
                continue
        reset = event.reset if isinstance(event.reset, refusals.KnownReset) else observed.reset
        if _wait_for_reset(worker, event, observed.window, reset, state, now, reset_wait, lines,
                           pending_head=False, journaled=identity in waits, dry_run=dry_run):
            waiting = True
        group.append((worker, event, observed))
    if waiting or not group:
        return lines
    with next_moves.next_moves_lock(wait=False):
        if role_map.read_role_map(fresh=True).workers_claude != route:
            return lines
        if (any(isinstance(entry, next_moves.WorkersMove) for entry in next_moves.read_next_moves())
                and isinstance(quota_alert.workers_move_trigger(now), role_map.NamedWorkersClaudeAccount)):
            return lines
        excluded = accounts.account_labels_for_logins(frozenset({login.casefold()})) | {source}
        placed = accounts.placement("workers", now, exclude=excluded, family=family,
                                    reading_age_minutes=int(stale_after.total_seconds() / 60))
        if isinstance(placed.reason, accounts.GroupNoRoom):
            text = source + " refused; " + accounts.no_room_line("claude", placed.reason.outcome)
            if not dry_run:
                _no_room_fault(state, "workers", source, route.until.isoformat(), group, text,
                               tuple(owner["name"] for owner, _, _ in group))
            return [text]
        assert isinstance(placed.label, str)
        window = refusals.window_name(group[0][2].window)
        why = f"{source} refused: {window} limit"
        if dry_run:
            return [f"workers: {why}; would move to {placed.label}"]
        if not quota_alert.request_refused_workers_move(source, placed.label, why, window, now):
            return ["workers: busy"]
        for owner, event, _ in group:
            _set_transition(state, owner["session_id"], event.entry_id, "group selected", "")
        _ = state["notices"].pop("move-fault:workers", None)
        _save_state(state)
        return [f"workers: {why}; requested move to {placed.label}"]


def _run(now: datetime, dry_run: bool, proof_group: frozenset[str] = NO_SESSION_FILTER, *,
         refresh_usage: Callable[[], None] = lambda: None, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> list[str]:
    account_config = accounts.read_account_settings(account_config)
    reset_wait = timedelta(minutes=account_config.whole("refusal_reset_wait_minutes"))
    stale_minutes = account_config.whole("usage_stale_minutes")
    stale_after = timedelta(minutes=stale_minutes)
    state = _load_state()
    original_state = deepcopy(state)
    configured = read_auto_move_rules() if not proof_group else ()
    heads = _auto_move_heads(configured)
    entries = moves.read_moves()
    ended = {entry["move_id"] for entry in entries if entry["kind"] == "wait ended"}
    for entry in entries:
        if (entry["tool"] == "claude" and entry["kind"] == "waited" and entry["move_id"] not in ended
                and (not proof_group or entry["subject"].split(": ", 1)[0] in proof_group)
                and datetime.fromisoformat(entry["reset"]) <= now and not dry_run):
            moves.append_move(moves.WaitEndedMove(kind="wait ended", at=now.isoformat(), tool="claude",
                subject=entry["subject"], move_id=entry["move_id"]))
    groups: dict[str, RefusedGroup] = {}
    lines: list[str] = []
    selected_groups = accounts.GroupAccounts() if proof_group else accounts.group_accounts()
    selection_checks = {group: _group_selection(selected_groups, group) for group in
                        (() if proof_group else accounts.CLAUDE_GROUPS)}
    unconfigured = {group for group in (() if proof_group else accounts.CLAUDE_GROUPS) if isinstance(accounts.group_label(selected_groups, group), accounts.GroupNotConfigured)}
    reported_unconfigured: set[accounts.ClaudeGroup] = set()
    live = [session for session in sessions.live_sessions()
        if not proof_group or session["sessionId"] in proof_group]
    trigger_started = monotonic()
    detected = session_refusals([session["sessionId"] for session in live], account_config=account_config)
    for session in live:
        session_id = session["sessionId"]
        previous = state["sessions"].get(session_id)
        if not previous or previous["state"] != "waited" or not isinstance(detected[session_id], NoSessionRefusal):
            continue
        waited = next((entry for entry in entries if entry["kind"] == "waited"
            and entry["move_id"] == previous["move_id"]), None)
        if waited is not None and datetime.fromisoformat(waited["reset"]) <= now:
            lines.append(_continue_wait(state, session_id, session["name"], previous, dry_run=dry_run))
    refused_ids = frozenset(session_id for session_id, refusal in detected.items()
        if isinstance(refusal, (TranscriptRefusal, ProofRefusal))
        and not ((previous := state["sessions"].get(session_id)) and previous["entry_id"] == refusal.entry_id
                 and previous["state"] in ("requested", "cancelled", "continued", "group selected")))
    refusing_logins: set[str] = set()
    step_times: dict[moves.MoveStep, float] = {}
    owner_started = monotonic()
    owners: list[RefusalOwner] = []
    workers: dict[str, RefusalOwner] = {}
    if refused_ids:
        waiting_ids = {identity for identity, saved in state["sessions"].items()
                       if saved["state"] == "waited" and isinstance(detected.get(identity), NoSessionRefusal)}
        for owner in live_owners(only=refused_ids | waiting_ids,
                                 workers=workers if not proof_group and role_map.is_role_map_host() else None):
            if owner["session_id"] not in refused_ids:
                continue
            refusal = detected[owner["session_id"]]
            if not _refused_before_start(owner, refusal):
                owners.append(owner)
        workers = {identity: worker for identity, worker in workers.items()
                   if not _refused_before_start(worker, detected[identity])}
        step_times[moves.MoveStep.OWNER_LOOKUP] = monotonic() - owner_started
    discovery_started = monotonic()
    all_members: dict[accounts.ClaudeGroup, list[accounts.LiveGroupMember]] = (
        _action_group_members() if owners else {group: [] for group in accounts.CLAUDE_GROUPS})
    if owners:
        step_times[moves.MoveStep.MEMBER_DISCOVERY] = monotonic() - discovery_started
    owner_groups: dict[str, accounts.ClaudeGroup | Literal["ungrouped"]] = {
        member.session_id: member.group for members in all_members.values() for member in members}
    owners = [session for session in owners if not isinstance(detected[session["session_id"]], ProofRefusal)
              or session["session_id"] not in owner_groups]
    try:
        group_families = {group: accounts.group_family(group) for group in set(owner_groups.values())
                          if group != "ungrouped"}
    except registry_rows.ObsoleteRoleSection as error:
        return [*lines, str(error)]
    weekly_groups: set[accounts.ClaudeGroup] = set()
    weekly_limit_owners: set[str] = set()
    for session in owners:
        session_id = session["session_id"]
        group_name = owner_groups.get(session_id, "ungrouped")
        head = heads.get(group_name) if group_name != "ungrouped" else None
        event = detected[session_id]
        if (head is None or not isinstance(head.at_reset, next_moves.NoTargetReset)
                or not isinstance(event, TranscriptRefusal)):
            continue
        source_dir = Path(session.get("config_dir", str(accounts.main_config_dir())))
        if not _current_weekly_limit(event, selection_checks[head.group], source_dir, now, stale_after):
            continue
        login = accounts.claude_login(source_dir)
        previous = state["sessions"].get(session_id)
        if not login:
            continue
        if previous and previous["entry_id"] == event.entry_id:
            if "refusal" in previous and (login.casefold() != previous["refusal"]["login"].casefold()
                    or not refusals.applies_to_family(_first_refusal(previous["refusal"]).family, group_families[head.group])):
                continue
            if previous["state"] == "waited" and any(
                    entry["kind"] == "waited" and entry["move_id"] == previous["move_id"]
                    and datetime.fromisoformat(entry["reset"]) <= now for entry in entries):
                continue
        _ = _observe_refusal(state, session_id, event, login, now, stale_after, dry_run=dry_run)
        refusing_logins.add(login.casefold())
        weekly_limit_owners.add(session_id)
        if head.group in weekly_groups:
            continue
        weekly_groups.add(head.group)
        limit = WeeklyLimitMove(head, selection_checks[head.group],
                                moves.MovePreparation(trigger_started, dict(step_times)))
        lines.extend(run_auto_moves(now, dry_run=dry_run, account_config=account_config, weekly_limits=(limit,),
                                    members=all_members))
        if not dry_run:
            state = _load_state()
            original_state = deepcopy(state)
    moved_groups: set[accounts.ClaudeGroup] = set()
    if weekly_groups and not dry_run:
        after_weekly = accounts.group_accounts()
        moved_groups.update(group for group in weekly_groups if after_weekly.get(group) != selected_groups.get(group))
        selected_groups = after_weekly
    other_owners = [session for session in owners if session["session_id"] not in weekly_limit_owners]
    other_completion = any(
        isinstance(target := accounts.group_label(selected_groups, group), str)
        and not accounts.group_completion_paused(group)
        and any(not accounts.session_on_account(member, target) for member in members)
        for group, members in all_members.items() if group not in weekly_groups)
    if not dry_run and (workers or other_owners or owners and (heads.keys() - weekly_groups or other_completion)):
        refresh_usage()
        now = max(now, datetime.now(timezone.utc))
    waiting_groups: set[accounts.ClaudeGroup] = set()
    tick_logins = frozenset(identity.login.casefold() for session in owners
        if isinstance(detected[session["session_id"]], TranscriptRefusal)
        if isinstance(identity := accounts.account_identity(Path(session.get("config_dir", str(accounts.main_config_dir())))),
                      agent_accounts.NumberedAccount))
    tick_excluded = accounts.account_labels_for_logins(tick_logins)
    journaled_waits = _journaled_waits(other_owners, detected, state, entries, dry_run)
    # A short reset wait applies to the whole group.
    for session in other_owners:
        group_name = owner_groups.get(session["session_id"], "ungrouped")
        if group_name == "ungrouped" or group_name in heads:
            continue
        if group_name in unconfigured:
            if group_name not in reported_unconfigured:
                lines.append(accounts.group_configuration_line(group_name))
                reported_unconfigured.add(group_name)
            continue
        refusal = detected[session["session_id"]]
        if isinstance(refusal, NoSessionRefusal):
            continue
        previous = state["sessions"].get(session["session_id"])
        if previous and previous["entry_id"] == refusal.entry_id and previous["state"] in ("requested", "cancelled", "continued", "group selected"):
            continue
        scope = refusal.family
        login = accounts.claude_login(Path(session.get("config_dir", str(accounts.main_config_dir()))))
        if previous and previous["entry_id"] == refusal.entry_id and "refusal" in previous:
            first = _first_refusal(previous["refusal"])
            scope = first.family
            window = first.window
            preflight_reset = first.reset
        else:
            reading = refusals.stored_reading_with_age("claude", login, now, stale_after)
            window = _refusal_window(refusal.window, reading, refusal.refused_at.at)
            preflight_reset: refusals.KnownReset | refusals.NoResetKnown = refusals.NoResetKnown()
            if isinstance(window, refusals.KnownWindow) and isinstance(reading, (refusals.FreshReading, refusals.StaleReading)):
                value = reading.weekly if window.name == "weekly" else reading.five_hour
                if isinstance(value, refusals.ReadingWindow):
                    preflight_reset = value.reset
        if not refusals.applies_to_family(scope, group_families[group_name]):
            continue
        if isinstance(refusal.reset, refusals.KnownReset):
            preflight_reset = refusal.reset
        if previous and previous["entry_id"] == refusal.entry_id and previous["state"] == "waited":
            waiting_groups.add(group_name)
            continue
        if isinstance(window, refusals.KnownWindow) and window.name == "five_hour" and isinstance(preflight_reset, refusals.KnownReset) and timedelta(0) < preflight_reset.at - now < reset_wait:
            waiting_groups.add(group_name)
            continue
    for session in other_owners:
        session_id = session["session_id"]
        refusal = detected[session_id]
        if isinstance(refusal, NoSessionRefusal):
            continue
        previous = state["sessions"].get(session_id)
        if previous and previous["entry_id"] == refusal.entry_id and previous["state"] in ("requested", "cancelled", "continued", "group selected"):
            continue
        group_name = owner_groups.get(session_id, "ungrouped")
        if (group_name in unconfigured
                and not (previous and previous["entry_id"] == refusal.entry_id and previous["state"] == "waited")):
            continue
        source_dir = Path(session.get("config_dir", str(accounts.main_config_dir())))
        login = accounts.claude_login(source_dir)
        account_refusal = _observe_refusal(state, session_id, refusal, login, now, stale_after, dry_run=dry_run)
        window, reset = account_refusal.window, account_refusal.reset
        wait_reset = refusal.reset if isinstance(refusal.reset, refusals.KnownReset) else reset
        journaled_wait = journaled_waits.get(session_id)
        if previous and previous["entry_id"] == refusal.entry_id and previous["state"] == "waited":
            waited = next((entry for entry in entries if entry["kind"] == "waited" and entry["move_id"] == previous["move_id"]), None)
            if waited is not None and datetime.fromisoformat(waited["reset"]) <= now:
                lines.append(_continue_wait(state, session_id, session["name"], previous, dry_run=dry_run))
                continue
        if (group_name != "ungrouped" and isinstance(target := accounts.group_label(selected_groups, group_name), str)
                and not refusals.applies_to_family(account_refusal.family, family := group_families[group_name])):
            assert isinstance(account_refusal.family, refusals.ModelFamily) and isinstance(family, refusals.ModelFamily)
            text = (f"{session['name']} refused on {account_refusal.family.name.title()} until {quota_alert.reset_display(reset)}"
                    + f"; {group_name} launch on {family.name.title()} and stay on {target}.")
            if dry_run or _notify_other_family_refusal(state, session_id, refusal.entry_id, text, now):
                lines.append(text)
            continue
        if isinstance(refusal, TranscriptRefusal):
            refusing_logins.add(login.casefold())
        if group_name in moved_groups:
            continue
        if _wait_for_reset(session, refusal, window, wait_reset, state, now, reset_wait, lines,
                           pending_head=group_name in heads, journaled=journaled_wait is not None, dry_run=dry_run):
            continue
        key = ("proof group" if proof_group else "proof:" + session_id if isinstance(refusal, ProofRefusal)
               else login.casefold()) if group_name == "ungrouped" else "group:" + group_name
        groups.setdefault(key, []).append((session, refusal, account_refusal))
    if not proof_group and (workers or "move-fault:workers" in state["notices"]):
        try:
            lines.extend(_request_refused_workers(workers, detected, state, entries, now, stale_after, reset_wait, dry_run))
        except next_moves.NextMovesBusy:
            lines.append("workers: busy")
        except (OSError, ValueError) as error:
            lines.append(f"workers: move refused: {error}")
    fingerprint = _reading_values_fingerprint()
    if dry_run:
        lines.insert(0, accounts.group_status_line(selected_groups))
    if not proof_group and any(key.startswith("group:") for key in groups):
        discovery_started = monotonic()
        all_members = _action_group_members()
        discovery_seconds = monotonic() - discovery_started
        step_times[moves.MoveStep.MEMBER_DISCOVERY] = step_times.get(moves.MoveStep.MEMBER_DISCOVERY, 0) + discovery_seconds

    busy_groups: set[accounts.ClaudeGroup] = set()
    no_room_groups: set[accounts.ClaudeGroup] = set()
    if not proof_group:
        for name in accounts.CLAUDE_GROUPS:
            if f"group:{name}" not in groups:
                # The refusal ended. An equal refusal inside the repeat time of move.alert_repeat_minutes sends nothing.
                _ = state["notices"].pop(f"move-fault:{name}", None)
    if not dry_run and state != original_state:
        _save_state(state)
    for login, group in groups.items():
        group_name = cast(accounts.ClaudeGroup, login.removeprefix("group:")) if login.startswith("group:") else "ungrouped"
        if group_name in waiting_groups:
            continue
        source_dir = Path(group[0][0].get("config_dir", str(accounts.main_config_dir())))
        source_login = accounts.claude_login(source_dir)
        default_identity = accounts.account_identity(accounts.main_config_dir())
        source = accounts.claude_config_label(source_dir)
        excluded = {source, *tick_excluded}
        for member, _, _ in group:
            member_identity = accounts.account_identity(Path(member.get("config_dir", str(accounts.main_config_dir()))))
            if isinstance(member_identity, agent_accounts.NumberedAccount):
                excluded.add(member_identity.label)
        if isinstance(default_identity, agent_accounts.NumberedAccount) and default_identity.login.casefold() in refusing_logins:
            excluded.add(default_identity.label)
        for named in accounts.checked_named_accounts():
            identity = accounts.account_identity(named.dir)
            if isinstance(identity, agent_accounts.NumberedAccount) and identity.login.casefold() in refusing_logins:
                excluded.add(canonical_label(named.label))
        if group_name == "ungrouped":
            families = {refusal.session_family for _, refusal, _ in group}
            chosen = accounts.pick("claude", now, exclude=frozenset(excluded), keep=accounts.NoKeep(),
                                   reading_age_minutes=stale_minutes,
                                   family=families.pop() if len(families) == 1 else refusals.UNKNOWN_FAMILY)
        else:
            try:
                placed = accounts.placement(group_name, now, exclude=frozenset(excluded), reading_age_minutes=stale_minutes,
                                            family=group_families[group_name])
            except registry_rows.ObsoleteRoleSection as error:
                lines.append(f"{group_name}: move refused: {error}")
                busy_groups.add(group_name)
                continue
            if isinstance(placed.reason, accounts.GroupNoRoom):
                chosen = placed.reason.outcome
            else:
                assert isinstance(placed.label, str) and isinstance(placed.dir, Path)
                chosen = accounts.PickedAccount(placed.label, placed.dir, 0, accounts.NoResetKnown())
        with ExitStack() as claim_scope:
            held_claim: accounts.GroupSelectionClaim | accounts.AcquireGroupSelectionClaim = accounts.ACQUIRE_GROUP_SELECTION_CLAIM
            if not dry_run and group_name != "ungrouped":
                try:
                    held_claim = claim_scope.enter_context(_write_for_selection(
                        group_name, selection_checks[group_name]))
                    if _completion_owned(group_name, moves.AnyGroupSelection(), lines):
                        target = selection_checks[group_name].account
                        for member, event, _ in group:
                            directory = Path(member.get("config_dir", str(accounts.main_config_dir())))
                            if isinstance(target, str) and accounts.claude_config_label(directory) != target:
                                _set_transition(state, member["session_id"], event.entry_id, "group selected", "")
                        _save_state(state)
                        busy_groups.add(group_name)
                        continue
                except accounts.GroupMoveBusy:
                    lines.append(f"{group_name}: {moves.GROUP_MOVE_BUSY_REASON}")
                    busy_groups.add(group_name)
                    continue
                except ObservedGroupSelectionChanged:
                    busy_groups.add(group_name)
                    continue
            if isinstance(chosen, accounts.NoAccountWithRoom):
                if group_name != "ungrouped":
                    no_room_groups.add(group_name)
                text = source + " refused; " + accounts.no_room_line("claude", chosen)
                lines.extend(f"{session['name']}: refused; {text}" for session, _, _ in group)
                if not dry_run:
                    before_decision = deepcopy(state)
                    for session, refusal, _ in group:
                        prior = state["sessions"].get(session["session_id"])
                        if not prior or prior["entry_id"] != refusal.entry_id or prior["state"] != "no room":
                            move_id = uuid4().hex
                            moves.append_move(moves.NoRoomMove(kind="no room", at=now.isoformat(), tool="claude",
                                subject=session["session_id"] + ": " + session["name"], move_id=move_id,
                                earliest_reset=chosen.earliest_reset.at.isoformat() if isinstance(chosen.earliest_reset, accounts.EarliestReset) else ""))
                            _set_transition(state, session["session_id"], refusal.entry_id, "no room", move_id)
                            if prior and prior["entry_id"] == refusal.entry_id and prior["state"] == "retry":
                                state["sessions"][session["session_id"]]["retry_decision"] = prior["move_id"]
                    notice_key = login if isinstance(group[0][1], ProofRefusal) else source_login.casefold()
                    if state["notices"].get(notice_key) != fingerprint:
                        _ = state["notices"].pop(notice_key, None)
                        if _notify_no_room(text, now, left_out="" if group_name == "ungrouped" else move_faults.receiver()):
                            state["notices"][notice_key] = fingerprint
                    if group_name != "ungrouped":
                        selected_by = selection_checks[group_name].move_id
                        _no_room_fault(state, group_name, source, selected_by if isinstance(selected_by, str) else "",
                                       group, text, _sessions_on_account(all_members.get(group_name, ()), source))
                    if state != before_decision:
                        _save_state(state)
                continue
            first_refusal = group[0][2]
            window_name = refusals.window_name(first_refusal.window)
            reset_text = first_refusal.reset.at.astimezone(refusal_zone()).isoformat() if isinstance(first_refusal.reset, refusals.KnownReset) else "unknown reset"
            why = f"{source} refused: {window_name} limit until {reset_text}"
            move_origin = accounts.RefusalOrigin(window_name, first_refusal.reset)
            refusal_ids = sorted((session["session_id"], refusal.entry_id) for session, refusal, _ in group)
            transition = accounts.GroupTransition(uuid5(NAMESPACE_URL, json.dumps(refusal_ids)).hex,
                                                  move_origin, accounts.RecordedTransitionReason(why))
            preparation = moves.MovePreparation(trigger_started, step_times)
            initial_batch = ""
            if not dry_run and group_name != "ungrouped":
                startup = moves.HandMoveWait(group_name, chosen.label, moves.MoveInitiator.AUTOMATIC)
                try:
                    transition = accounts.set_group_account(group_name, chosen.label, why=why, now=now,
                                                            origin=move_origin, held_claim=held_claim,
                                                            move_id=startup.batch_id, hand_wait=startup,
                                                            keep_claim=claim_scope)
                    preparation = preparation.admitted()
                except moves.GroupAdmissionClosed:
                    lines.append(f"{group_name}: {moves.USER_STOP_REASON}")
                    busy_groups.add(group_name)
                    continue
                initial_batch = startup.batch_id
            by_id = {session["session_id"]: refusal for session, refusal, _ in group}
            batches: dict[str, list[str]] = {}
            if group_name != "ungrouped":
                lines.extend(f"{session.name}: refused group {group_name}; move to {chosen.label}" for session in all_members[group_name]
                             if session.session_id not in {item[0]["session_id"] for item in group})
            for session, _, _ in group:
                lines.append(f"{session['name']}: refused; move from {source} to {chosen.label}")
                prior = state["sessions"].get(session["session_id"])
                if not dry_run and prior and prior["state"] == "no room":
                    moves.append_move(moves.RoomAgainMove(kind="room again", at=now.isoformat(), tool="claude",
                        subject=session["session_id"] + ": " + session["name"], move_id=prior["move_id"], label=chosen.label))
            if dry_run:
                if group_name != "ungrouped":
                    selected_groups[group_name] = chosen.label
                    moved_groups.add(group_name)
                continue
            if group_name != "ungrouped":
                selected_groups[group_name] = chosen.label
                moved_groups.add(group_name)
                for session, refusal, _ in group:
                    _set_transition(state, session["session_id"], refusal.entry_id, "group selected", "")
                # The chosen group account survives a member's failed request or interrupted delivery.
                _save_state(state)
                batches[transition.move_id] = [session.session_id for session in all_members[group_name]]
            else:
                for identity, refusal in by_id.items():
                    prior = state["sessions"].get(identity)
                    decision = transition.move_id
                    if prior and prior["entry_id"] == refusal.entry_id:
                        decision = (prior.get("retry_decision") or
                                    (prior["move_id"] if prior["state"] == "retry" else "")) or decision
                    batches.setdefault(decision, []).append(identity)
                    _set_transition(state, identity, refusal.entry_id, "retry", decision)
                # The decision survives an interruption before a move returns.
                _save_state(state)
            before_results = deepcopy(state)
            for decision, members in batches.items():
                available = _available_members(tuple(members)) if group_name == "ungrouped" else tuple(members)
                intent = (moves.ExplicitMoveTarget.REQUESTED_ACCOUNT if group_name == "ungrouped"
                          else moves.SelectedGroupMove(group_name, decision, initial_batch))
                with moves.use_move_preparation(preparation):
                    outcomes = accounts.move_sessions(available, chosen.label, why=why, cause="refusal",
                                                      intent=intent) if available else ()
                for outcome in outcomes:
                    lines.append(accounts.move_result_line(outcome))
                    if (refusal := by_id.get(outcome.session_id)) is None:
                        continue
                    accepted = (isinstance(outcome, (stop_results.ClaudeUp, stop_results.MoveHandedOff))
                                and not isinstance(outcome, moves.MoveInProgress))
                    _set_transition(state, outcome.session_id, refusal.entry_id,
                        "requested" if accepted else "group selected" if group_name != "ungrouped" else "retry",
                        decision if accepted or group_name == "ungrouped" else "")
            if state != before_results:
                _save_state(state)
    if not proof_group:
        before_rules = dict(selected_groups)
        lines.extend(run_auto_moves(now, dry_run=dry_run, moved_groups=frozenset(moved_groups | busy_groups),
                                    account_config=account_config, skip_groups=frozenset(weekly_groups),
                                    members=all_members))
        if not dry_run:
            selected_groups = accounts.group_accounts()
            moved_groups.update(group for group in accounts.CLAUDE_GROUPS
                                if selected_groups.get(group) != before_rules.get(group))
            state = _load_state()
            original_state = deepcopy(state)
    if not proof_group:
        skipped = frozenset(moved_groups | waiting_groups | no_room_groups | busy_groups)
        lines.extend(_complete_groups(now, dry_run=dry_run, selected_groups=selected_groups, skipped=skipped, state=state,
                                      refusals_of=lambda ids: {session_id: detected[session_id] for session_id in ids
                                                               if session_id in detected},
                                      stale_after=stale_after))
    if not proof_group and not dry_run and state != original_state:
        _save_state(state)
    return lines


SessionRefusals = Mapping[str, TranscriptRefusal | ProofRefusal | NoSessionRefusal]


def _eligible_groups(selected_groups: accounts.GroupAccounts,
                     skipped: frozenset[accounts.ClaudeGroup]) -> dict[accounts.ClaudeGroup, str]:
    """Map each committed group that this pass may complete to its selected account."""
    return {group: target for group in accounts.CLAUDE_GROUPS
            if group not in skipped and (group != "producers" or group in selected_groups)
            and isinstance(target := accounts.group_label(selected_groups, group), str)
            and not accounts.group_completion_paused(group)}


def _completion_members(observed: Mapping[accounts.ClaudeGroup, list[accounts.LiveGroupMember]],
                        group_name: accounts.ClaudeGroup, target: str, state: WatchState,
                        refusals_of: Callable[[list[str]], SessionRefusals]) -> list[accounts.LiveGroupMember]:
    off_target = [session for session in observed.get(group_name, ())
                  if not accounts.session_on_account(session, target)]
    # A cancelled refusal stays on its account until a new refusal entry.
    cancelled = {session.session_id for session in off_target
                 if (watched := state["sessions"].get(session.session_id)) is not None and watched["state"] == "cancelled"}
    current: SessionRefusals = refusals_of(sorted(cancelled)) if cancelled else {}
    return [session for session in off_target
            if not (session.session_id in cancelled
                    and isinstance(refusal := current.get(session.session_id), TranscriptRefusal)
                    and state["sessions"][session.session_id]["entry_id"] == refusal.entry_id)]


def _available_group_members(members: list[accounts.LiveGroupMember]) -> list[accounts.LiveGroupMember]:
    available = set(_available_members(tuple(session.session_id for session in members)))
    return [session for session in members if session.session_id in available]


def _target_refused(target: str, group_name: accounts.ClaudeGroup, now: datetime, stale_after: timedelta) -> bool:
    login = accounts.claude_login(accounts.claude_account_dir(target))
    return refusals.blocking(refusals.load(), "claude", login, accounts.group_family(group_name),
                             refusals.stored_reading_with_age("claude", login, now, stale_after), now) is not None


def _completion_why(group_name: accounts.ClaudeGroup, target: str, transition: accounts.GroupTransition) -> str:
    if isinstance(transition.origin, accounts.AutoOrigin):
        return transition.why.text if isinstance(transition.why, accounts.RecordedTransitionReason) else ""
    return f"complete {group_name} move to {target}"


def _completion_owned(group: accounts.ClaudeGroup, selection: str | moves.AnyGroupSelection, lines: list[str]) -> bool:
    batch = moves.running_group_batch(group, selection)
    if batch is None:
        return False
    lines.append(f"{group}: move {batch.progress.batch_id} (pid {batch.owner.pid}) is completing this selection")
    return True


def _complete_groups(now: datetime, *, dry_run: bool, selected_groups: accounts.GroupAccounts,
                     skipped: frozenset[accounts.ClaudeGroup], state: WatchState,
                     refusals_of: Callable[[list[str]], SessionRefusals], stale_after: timedelta) -> list[str]:
    """A committed group choice is stable. Complete its off-target local members without choosing again."""
    if not dry_run:
        from scripts.agents import stop_resume
        stop_resume.complete_late_resumes()
    trigger_started = monotonic()
    lines: list[str] = []
    eligible = _eligible_groups(selected_groups, skipped)
    if not eligible:
        return lines
    # Reports can suggest work. A changed registry also finds late arrivals.
    discovery_started = monotonic()
    cached = accounts.live_group_members()
    discovery_seconds = monotonic() - discovery_started
    previous = _report_sessions.get()
    changed = isinstance(previous, NoSessionObservation) or previous != _session_identities()
    if not changed and not any(_completion_members(cached, group, target, state, refusals_of)
                               for group, target in eligible.items()):
        return lines
    latest_requests = None
    with herdr.process_action():
        discovery_started = monotonic()
        all_members = accounts.live_group_members()
        discovery_seconds += monotonic() - discovery_started
        for group_name, target in eligible.items():
            members = _available_group_members(_completion_members(all_members, group_name, target, state, refusals_of))
            if not members:
                continue
            if latest_requests is None:
                # A move can reach its target after the first journal read.
                latest_requests = _latest_claude_requests(moves.read_moves())
            transition = accounts.group_transition(group_name)
            selected_at = transition.at if isinstance(transition, accounts.GroupTransition) else None
            members = [session for session in members
                       if not _stays_on_its_account(session, latest_requests, target, selected_at)]
            if not members:
                continue
            try:
                target_refused = _target_refused(target, group_name, now, stale_after)
            except registry_rows.ObsoleteRoleSection as error:
                lines.append(f"{group_name}: move refused: {error}")
                continue
            if dry_run:
                if target_refused:
                    lines.append(f"{group_name}: move refused: {target} holds an unresolved refusal")
                else:
                    lines.extend(accounts.move_preview_line(session, target) for session in members)
            else:
                preparation = moves.MovePreparation(trigger_started, {
                    moves.MoveStep.MEMBER_DISCOVERY: discovery_seconds})
                with ExitStack() as startup_scope:
                    try:
                        with _write_for_selection(group_name, GroupSelection(target, transition), completion=True) as claim:
                            if isinstance(transition, accounts.GroupTransition) and _completion_owned(
                                    group_name, transition.move_id, lines):
                                continue
                            if target_refused:
                                lines.append(f"{group_name}: move refused: {target} holds an unresolved refusal")
                                continue
                            startup = moves.HandMoveWait(group_name, target, moves.MoveInitiator.AUTOMATIC)
                            if isinstance(transition, accounts.NoGroupTransition):
                                transition = accounts.set_group_account(group_name, target,
                                    why=f"complete {group_name} move to {target}", now=now, held_claim=claim,
                                    move_id=startup.batch_id, hand_wait=startup, keep_claim=startup_scope)
                            else:
                                accounts.stage_group_completion(startup, transition, startup_scope)
                            preparation = preparation.admitted()
                    except (accounts.GroupMoveBusy, ObservedGroupSelectionChanged, moves.GroupAdmissionClosed):
                        continue
                    with moves.use_move_preparation(preparation):
                        outcomes = accounts.move_sessions(tuple(session.session_id for session in members), target,
                            why=_completion_why(group_name, target, transition),
                            cause=accounts.move_origin_fields(transition.origin)["cause"],
                            intent=moves.SelectedGroupMove(group_name, transition.move_id, startup.batch_id))
                    lines.extend(accounts.move_result_line(outcome) for outcome in outcomes)
    return lines


# Preserve the watcher API while sharing replay evidence with quota_alert.
RecordedAutoMoves = role_map.RecordedAutoMoves
UnreadableAutoMoveHistory = role_map.UnreadableAutoMoveHistory


def recorded_auto_moves() -> RecordedAutoMoves | UnreadableAutoMoveHistory:
    return role_map.recorded_auto_moves(accounts.roles_history_file())


@dataclass(frozen=True)
class BlockedAutoMoveTargets:
    reasons: tuple[tuple[AutoMoveRule, BlockedHeadReason], ...]


def _choose_auto_move_target(rule: AutoMoveRule, current_account: str, now: datetime,
                             account_config: conf.ConfigRead, *, dry_run: bool = False,
                             weekly_limit: bool = False) -> AutoMoveRule | BlockedAutoMoveTargets:
    held_refusals = refusals.load()
    families = accounts.group_model_families(rule.group)
    stale_after = timedelta(minutes=account_config.whole("usage_stale_minutes"))
    blocked: list[tuple[AutoMoveRule, BlockedHeadReason]] = []
    for label in (rule.to, *rule.fallback_targets):
        candidate = replace(rule, to=label)
        if current_account == label:
            return candidate
        result = quota_alert.check_claude_move_target(
            label, families, rule.when.percent, rule.when.measure, now, stale_after, held_refusals,
            clock=lambda: datetime.now(timezone.utc), dry_run=dry_run, weekly_limit=weekly_limit)
        if isinstance(result, accounts.TargetCanWork):
            return candidate
        blocked.append((candidate, result))
    return BlockedAutoMoveTargets(tuple(blocked))


def _remove_auto_move_entries(entry_ids: frozenset[str]) -> None:
    positions: Counter[accounts.ClaudeGroup] = Counter()
    remaining: list[next_moves.NextMove] = []
    lines: list[str] = []
    for entry in next_moves.read_next_moves():
        if isinstance(entry, next_moves.ClaudeGroupMove):
            positions[entry.group] += 1
            if entry.id in entry_ids:
                trigger = next_moves.format_next_move_trigger(entry)
                lines.append(f"Removed next move {entry.group} {positions[entry.group]} at {trigger} to {entry.to}.")
                continue
        remaining.append(entry)
    if lines:
        next_moves.write_next_moves(tuple(remaining))
        for line in lines:
            try:
                print(line, flush=True)
            except OSError:
                pass


@dataclass(frozen=True)
class AutoMoveTargetSelected:
    """The selected account satisfies the entry."""


@dataclass(frozen=True)
class AutoMoveNotDue:
    line: str = ""


@dataclass(frozen=True)
class AutoMoveCheck:
    action: AutoMoveRule | AutoMoveTargetSelected | AutoMoveNotDue | BlockedAutoMoveTargets
    hold: HoldStarted | NoActiveAutoHold


@dataclass(frozen=True)
class PreviewSelection:
    """The caller can report the decision without writing it."""


@dataclass(frozen=True)
class ReadLocalAutoMoveSources:
    """Read the local usage store for the current selection."""


AutoMoveSourceReadings = Mapping[str, refusals.FreshReading] | ReadLocalAutoMoveSources
_READ_LOCAL_AUTO_MOVE_SOURCES = ReadLocalAutoMoveSources()


def _check_auto_move(rule: AutoMoveRule, selection: GroupSelection, observed_at: datetime,
                     hold: HoldStarted | NoActiveAutoHold, now: datetime, account_config: conf.ConfigRead,
                     *, dry_run: bool, moved_groups: frozenset[accounts.ClaudeGroup],
                     source_readings: AutoMoveSourceReadings, weekly_limit: bool) -> AutoMoveCheck:
    if selection.account == rule.to:
        return AutoMoveCheck(AutoMoveTargetSelected(), NoActiveAutoHold())
    if isinstance(selection.account, accounts.GroupNotConfigured) or rule.group in moved_groups:
        return AutoMoveCheck(AutoMoveNotDue(), hold)
    if isinstance(rule.at_reset, next_moves.TargetReset):
        if now < rule.at_reset.at:
            return AutoMoveCheck(AutoMoveNotDue(), NoActiveAutoHold())
        return _chosen_auto_move(rule, selection.account, now, account_config, NoActiveAutoHold(), dry_run=dry_run)
    if weekly_limit:
        return _chosen_auto_move(rule, selection.account, now, account_config, NoActiveAutoHold(), dry_run=dry_run,
                                 weekly_limit=True)
    stale_after = timedelta(minutes=account_config.whole("usage_stale_minutes"))
    if isinstance(source_readings, ReadLocalAutoMoveSources):
        login = accounts.claude_login(accounts.claude_account_dir(selection.account))
        source = refusals.stored_reading_with_age("claude", login, now, stale_after)
    else:
        source = source_readings.get(selection.account, refusals.NoReading())
    if rule.when.measure is next_moves.QuotaMeasure.FABLE:
        window = accounts.fable_weekly_reading(source, now, stale_after)
        if isinstance(window, refusals.NoWindow):
            return AutoMoveCheck(AutoMoveNotDue(
                f"{rule.group}: {accounts.FABLE_WEEKLY_UNREADABLE} on {selection.account}"), hold)
    elif isinstance(source, refusals.FreshReading):
        window = source.weekly
    else:
        return AutoMoveCheck(AutoMoveNotDue(), hold)
    if window.left > rule.when.percent:
        return AutoMoveCheck(AutoMoveNotDue(), NoActiveAutoHold())
    mode = rule.when.hold_mode
    if isinstance(mode, next_moves.HalfPointHold) or mode.minutes > 0:
        if isinstance(hold, NoActiveAutoHold):
            duration = next_moves.resolve_hold(mode, selection.account, now, account_config=account_config)
            hold_rule = HoldRuleScope(rule.group, rule.to, rule.when.measure)
            hold = HoldStarted(selection.account, observed_at, selection.move_id, rule.when.percent, duration, hold_rule)
        if (now - hold.at).total_seconds() / 60 < hold.duration.minutes:
            return AutoMoveCheck(AutoMoveNotDue(), hold)
    return _chosen_auto_move(rule, selection.account, now, account_config, hold, dry_run=dry_run)


def _chosen_auto_move(rule: AutoMoveRule, account: str, now: datetime, account_config: conf.ConfigRead,
                      hold: HoldStarted | NoActiveAutoHold, *, dry_run: bool,
                      weekly_limit: bool = False) -> AutoMoveCheck:
    if weekly_limit:
        chosen = _choose_auto_move_target(rule, account, now, account_config, dry_run=dry_run, weekly_limit=True)
    elif dry_run:
        chosen = _choose_auto_move_target(rule, account, now, account_config, dry_run=True)
    else:
        chosen = _choose_auto_move_target(rule, account, now, account_config)
    if isinstance(chosen, AutoMoveRule) and chosen.to == account:
        return AutoMoveCheck(AutoMoveTargetSelected(), NoActiveAutoHold())
    return AutoMoveCheck(chosen, hold)


def _apply_auto_move_check(rule: AutoMoveRule, selection: GroupSelection, check: AutoMoveCheck,
                           state: WatchState, now: datetime, account_config: conf.ConfigRead,
                           claim: accounts.GroupSelectionClaim | PreviewSelection, preparation: moves.MovePreparation,
                           *, weekly_limit: bool, members: GroupMembers) -> list[str]:
    action = check.action
    dry_run = isinstance(claim, PreviewSelection)
    before = deepcopy(state)
    if not dry_run:
        if isinstance(check.hold, HoldStarted):
            state.setdefault("auto_move_holds", {})[rule.entry_id] = check.hold
        else:
            _ = state.get("auto_move_holds", {}).pop(rule.entry_id, None)
    if isinstance(action, AutoMoveNotDue):
        lines = [action.line] if action.line else []
    elif isinstance(action, AutoMoveTargetSelected):
        lines = [f"{rule.group}: unchanged"] if dry_run else []
        if not dry_run:
            _remove_auto_move_entries(frozenset({rule.entry_id}))
            _forget_head_notices(state, rule.entry_id)
    elif isinstance(action, BlockedAutoMoveTargets):
        assert isinstance(selection.account, str)
        blocked_rule, reason = action.reasons[0]
        log_only = not rule.fallback_targets and isinstance(reason, TargetAccountUnavailable)
        line = _record_blocked_head(state, blocked_rule, reason, now, dry_run, account_label=selection.account, members=members,
                                    fault_only=log_only, other_targets=action.reasons[1:])
        lines = [reason.reason if isinstance(reason, TargetAccountUnavailable) and log_only else line]
    else:
        assert isinstance(selection.account, str)
        why = f"auto: {rule.entry_id}"
        if isinstance(claim, PreviewSelection):
            return [f"{rule.group}: {why}; would move from {selection.account} to {action.to}"]
        discovery_started = monotonic()
        members = _action_group_members()
        preparation = preparation.with_step(moves.MoveStep.MEMBER_DISCOVERY, monotonic() - discovery_started)
        destination = accounts.NamedAccount(action.to, accounts.account_dir(action.to))
        checked_at = datetime.now(timezone.utc)
        admission = accounts.move_target_sign_in(destination, checked_at)
        if isinstance(admission, accounts.MoveTargetSignedIn):
            stale_after = timedelta(minutes=account_config.whole("usage_stale_minutes"))
            reading = refusals.stored_reading_with_age("claude", admission.identity.login, checked_at, stale_after)
            if isinstance(reading, refusals.FreshReading):
                admission = accounts.claude_move_usage_refusal(action.to, reading, checked_at)
        if isinstance(admission, accounts.MoveRefused):
            lines = [_record_blocked_head(state, rule, TargetPreparationRefused(admission.reason, admission.quota_summary), checked_at, False,
                                          account_label=selection.account, members=members)]
        else:
            trigger = (f"{selection.account} reached its weekly limit" if weekly_limit else
                       f"{rule.to} reset" if isinstance(rule.at_reset, next_moves.TargetReset) else
                       f"{selection.account} at {next_moves.format_next_move_threshold(rule.when.percent, rule.when.measure)}")
            return _start_scheduled_move(rule, action, selection.account, members, state, now, claim, why, preparation,
                                         trigger=trigger)
    if not dry_run and state != before:
        _save_state(state)
    return lines


def _scheduled_batch_id(rule: AutoMoveRule) -> str:
    return uuid5(NAMESPACE_URL, f"accounts/scheduled-move/{rule.entry_id}").hex


def _start_scheduled_move(rule: AutoMoveRule, action: AutoMoveRule, source: str,
                          members: Mapping[accounts.ClaudeGroup, list[accounts.LiveGroupMember]], state: WatchState, now: datetime,
                          claim: accounts.GroupSelectionClaim, why: str, preparation: moves.MovePreparation, *,
                          trigger: str) -> list[str]:
    startup = moves.HandMoveWait(rule.group, action.to, moves.MoveInitiator.AUTOMATIC, _scheduled_batch_id(rule))
    with ExitStack() as startup_scope:
        try:
            transition = accounts.set_group_account(rule.group, action.to, why=why, now=now, origin=accounts.AutoOrigin(),
                                                    held_claim=claim, move_id=startup.batch_id, hand_wait=startup,
                                                    keep_claim=startup_scope)
            preparation = preparation.admitted()
        except moves.GroupAdmissionClosed:
            transition = None
        _remove_auto_move_entries(frozenset({rule.entry_id}))
        _forget_head_notices(state, rule.entry_id)
        _ = state.get("auto_move_holds", {}).pop(rule.entry_id, None)
        _save_state(state)
        if transition is None:
            return [f"{rule.group}: {moves.USER_STOP_REASON}"]
        ids = tuple(member.session_id for member in members.get(rule.group, ()))
        with moves.use_move_preparation(preparation):
            outcomes = accounts.move_sessions(ids, action.to, why=trigger, cause="auto",
                                              intent=moves.SelectedGroupMove(rule.group, transition.move_id, startup.batch_id)) if ids else ()
    return [f"{rule.group}: {why}; move from {source} to {action.to}",
            *(accounts.move_result_line(outcome) for outcome in outcomes)]


@dataclass(frozen=True)
class AutoMoveReplay:
    consumed: frozenset[str]
    deferred: frozenset[accounts.ClaudeGroup]


def _replay_auto_moves(rules: list[AutoMoveRule], state: WatchState, now: datetime, *, dry_run: bool) -> AutoMoveReplay:
    deferred: set[accounts.ClaudeGroup] = set()
    with ExitStack() as claims:
        if not dry_run:
            groups = {rule.group for rule in rules}
            for group in accounts.CLAUDE_GROUPS:
                if group not in groups:
                    continue
                try:
                    selection = _read_group_selection(group)
                    _ = claims.enter_context(_write_for_selection(group, selection))
                except (accounts.GroupMoveBusy, ObservedGroupSelectionChanged):
                    deferred.add(group)
        eligible = [rule for rule in rules if rule.group not in deferred]
        recorded = role_map.repair_selected_auto_moves(tuple(role_map.AutoMoveTarget(rule.entry_id, rule.group, target)
            for rule in eligible for target in (rule.to, *rule.fallback_targets)), now, dry_run=dry_run)
        consumed = frozenset(rule.entry_id for rule in eligible
                             if isinstance(recorded, RecordedAutoMoves) and rule.entry_id in recorded.entry_ids)
        if consumed and not dry_run:
            before = deepcopy(state)
            _remove_auto_move_entries(consumed)
            for entry_id in consumed:
                _ = state.get("auto_move_holds", {}).pop(entry_id, None)
                _forget_head_notices(state, entry_id)
            if state != before:
                _save_state(state)
    return AutoMoveReplay(consumed, frozenset(deferred))


def _run_auto_moves_locked(now: datetime, *, source_readings: AutoMoveSourceReadings, dry_run: bool = False,
                   weekly_limits: tuple[WeeklyLimitMove, ...] = (),
                   skip_groups: frozenset[accounts.ClaudeGroup] = NO_MOVED_GROUPS,
                   moved_groups: frozenset[accounts.ClaudeGroup] = NO_MOVED_GROUPS, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS,
                   members: GroupMembers = NO_GROUP_MEMBERS) -> list[str]:
    """Apply log entries after the refusal pass while holding the log lock."""
    account_config = accounts.read_account_settings(account_config)
    if socket.gethostname().split(".", 1)[0] != role_map.ROLE_MAP_HOST:
        return []
    configured = read_auto_move_rules()
    rules = [rule for rule in configured if isinstance(rule, AutoMoveRule)]
    canceled = frozenset(rule.entry_id for rule in rules
                         if moves.group_stop_request(rule.group, _scheduled_batch_id(rule), "") is not None)
    if canceled:
        if not dry_run:
            _remove_auto_move_entries(canceled)
        rules = [rule for rule in rules if rule.entry_id not in canceled]
    lines = [] if weekly_limits else [rule.reason for rule in configured if isinstance(rule, UnreadableNextMoveLog)]
    state = _load_state()
    original = deepcopy(state)
    heads = _auto_move_heads(rules)
    head_ids = {rule.entry_id for rule in heads.values()}
    for hold_ids in (state.get("auto_move_holds", {}), state.get("auto_move_notices", {}), state.get("move_fault_notices", {})):
        for entry_id in set(hold_ids) - head_ids:
            del hold_ids[entry_id]
    if not dry_run and state != original:
        _save_state(state)
    active_groups = ({limit.rule.group for limit in weekly_limits} if weekly_limits else heads.keys() - skip_groups)
    replay = _replay_auto_moves([rule for rule in rules if rule.group in active_groups], state, now, dry_run=dry_run)
    for rule in heads.values():
        if rule.group not in active_groups or rule.entry_id in replay.consumed or rule.group in replay.deferred:
            continue
        selection = _read_group_selection(rule.group)
        observed_at = datetime.now(timezone.utc)
        hold = _current_saved_hold(state.get("auto_move_holds", {}), rule, selection)
        limit = next((limit for limit in weekly_limits if limit.rule == rule and limit.selection == selection), None)
        if weekly_limits and limit is None:
            continue
        preparation = limit.preparation if limit is not None else moves.MovePreparation(monotonic())
        try:
            check = _check_auto_move(rule, selection, observed_at, hold, now, account_config,
                                     dry_run=dry_run, moved_groups=moved_groups, source_readings=source_readings,
                                     weekly_limit=limit is not None)
        except registry_rows.ObsoleteRoleSection as error:
            lines.append(f"{rule.group}: move refused: {error}")
            continue
        try:
            with nullcontext(PreviewSelection()) if dry_run else _write_for_selection(rule.group, selection) as claim:
                if limit is not None and not dry_run and _completion_owned(rule.group, moves.AnyGroupSelection(), lines):
                    continue
                lines.extend(_apply_auto_move_check(rule, selection, check, state, now, account_config, claim, preparation,
                                                    weekly_limit=limit is not None, members=members))
        except (accounts.GroupMoveBusy, ObservedGroupSelectionChanged):
            continue
    return lines


@role_map.role_map_command
def run_auto_moves(now: datetime, *, dry_run: bool = False,
                   source_readings: AutoMoveSourceReadings = _READ_LOCAL_AUTO_MOVE_SOURCES,
                   weekly_limits: tuple[WeeklyLimitMove, ...] = (),
                   skip_groups: frozenset[accounts.ClaudeGroup] = NO_MOVED_GROUPS,
                   moved_groups: frozenset[accounts.ClaudeGroup] = NO_MOVED_GROUPS, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS,
                   members: GroupMembers = NO_GROUP_MEMBERS) -> list[str]:
    """Consume entries under the log lock. Supplied source readings use account labels.

    The members are those that the caller has read. They name the sessions of a move fault.
    """
    account_config = accounts.read_account_settings(account_config)
    if socket.gethostname().split(".", 1)[0] != role_map.ROLE_MAP_HOST:
        return []
    if dry_run:
        return _run_auto_moves_locked(now, dry_run=True, moved_groups=moved_groups,
                                      source_readings=source_readings, account_config=account_config,
                                      weekly_limits=weekly_limits, skip_groups=skip_groups, members=members)
    with next_moves.next_moves_lock():
        return _run_auto_moves_locked(now, moved_groups=moved_groups, source_readings=source_readings,
                                      account_config=account_config, weekly_limits=weekly_limits, skip_groups=skip_groups,
                                      members=members)


def renew_expired_logins(now: datetime, dry_run: bool, *, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> list[str]:
    """Probe local accounts with missing or expired login tokens."""
    account_config = accounts.read_account_settings(account_config)
    if dry_run:
        return _login_probes(now, True, account_config)
    lock = accounts.login_renewals_file().with_suffix(".probe.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(lock):
        return _login_probes(now, False, account_config)


def _login_probes(now: datetime, dry_run: bool, account_config: conf.ConfigRead) -> list[str]:
    stored = usage_store.load()
    attempts = accounts.login_renewal_attempts()
    lines: list[str] = []
    renewal_interval = timedelta(minutes=account_config.whole("login_renewal_interval_minutes"))
    for named in accounts.checked_named_accounts():
        identity = accounts.account_identity(named.dir)
        if not isinstance(identity, agent_accounts.NumberedAccount):
            continue
        usage = stored.get(usage_store.key("Claude", identity.login), {})
        if usage_store.latest_read_outcome(usage) not in (agent_accounts.UsageReadOutcome.STALE_TOKEN,
                                                       agent_accounts.UsageReadOutcome.NO_LOGIN_TOKEN):
            continue
        reset = weekly_windows.reset_time(usage["weekly"]) if "weekly" in usage else None
        if accounts.next_login_renewal(attempts.get(named.label), reset or accounts.NoResetKnown(),
                                       now, renewal_interval) > now:
            continue
        if dry_run:
            lines.append(f"would renew {named.label}")
            continue
        result = accounts.renew_login(named.label, account_config=account_config)
        accounts.save_login_renewal_attempt(named.label, accounts.LoginRenewalAttempt(now, result))
        lines.append(f"{named.label} login renewed" if isinstance(result, accounts.LoginRenewed)
                     else f"{named.label} login renewal failed: {result.detail}")
    return lines


@role_map.role_map_command
def run(now: datetime | None = None, *, dry_run: bool = False, proof_group: frozenset[str] = NO_SESSION_FILTER,
        refresh_usage: Callable[[], None] = lambda: None, recover_units: bool = True, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> list[str]:
    account_config = accounts.read_account_settings(account_config)
    from scripts.accounts import unit_watchdog

    at = now or datetime.now(timezone.utc)
    renewed = renew_expired_logins(at, dry_run, account_config=account_config)
    if dry_run:
        lines = [*renewed, *_run(at, True, proof_group, account_config=account_config),
                 *(unit_watchdog.run(at, dry_run=True) if not proof_group and recover_units else [])]
    else:
        with _watch_lock():
            # Another caller can save a reading while this pass waits for the probe lock.
            at = max(at, datetime.now(timezone.utc))
            lines = [*renewed, *_run(at, False, proof_group, refresh_usage=refresh_usage, account_config=account_config),
                     *(unit_watchdog.run(at, dry_run=False) if not proof_group and recover_units else [])]
            if not proof_group:
                try:
                    lines.extend(send_ended_move_faults())
                except ENDED_MOVE_ERRORS as error:
                    lines.append(f"ended moves: {' '.join(str(error).splitlines())}")
    if not proof_group and socket.gethostname().split(".", 1)[0] == role_map.ROLE_MAP_HOST:
        try:
            lines.extend(accounts.run_queued_profile_moves(at, dry_run=dry_run, detached=True,
                                                           account_config=account_config))
        except (OSError, ValueError) as error:
            lines.append(f"Profile move queue: {error}")
    return lines


class WatchCommandLine(argparse.Namespace):
    dry_run: bool = False
    assume_refused: list[str] | None = None
    reset_in: float | None = None
    proof_group: list[str] | None = None


def main(argv: list[str] | None = None, *, account_config: conf.ConfigRead | accounts.ReadCurrentAccountSettings = accounts.CURRENT_ACCOUNT_SETTINGS) -> int:
    account_config = accounts.read_account_settings(account_config)
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--dry-run", action="store_true")
    _ = parser.add_argument("--assume-refused", nargs=2, metavar=("SESSION", "WINDOW"))
    _ = parser.add_argument("--reset-in", type=float)
    _ = parser.add_argument("--proof-group", nargs="+")
    args = parser.parse_args(argv, namespace=WatchCommandLine())
    if args.reset_in is not None and not args.assume_refused:
        parser.error("--reset-in requires --assume-refused")
    if args.proof_group and not args.assume_refused:
        parser.error("--proof-group requires --assume-refused")
    proof_ids: set[str] = set()
    if args.assume_refused:
        name, window = args.assume_refused
        if window not in ("weekly", "five-hour"):
            parser.error("window must be weekly or five-hour")
        from scripts.production import staff
        record = staff.initial_snapshot()
        owners = live_owners()
        selected: dict[str, RefusalOwner] = {}
        for probe in [name, *(args.proof_group or [])]:
            matching = [session for session in owners if session["session_id"] == probe
                        or (member.name if (member := record.by_current_session(session["session_id"]))
                            is not None else "") == probe]
            if len(matching) != 1:
                parser.error("name or id must identify one local live owner")
            selected[matching[0]["session_id"]] = matching[0]
        if args.proof_group:
            proof_ids.update(selected)
        now = datetime.now(timezone.utc)
        held = ProofRefusal(uuid4().hex, RefusedAt(now), refusals.KnownWindow(
            "weekly" if window == "weekly" else "five_hour"),
            refusals.KnownReset(now + timedelta(minutes=float(args.reset_in)))
            if args.reset_in is not None else refusals.NoResetKnown())
        assumed = {session_id: held for session_id in selected} if not args.dry_run else {}
    else:
        assumed = {}
    token = _assumed_refusals.set(assumed)
    try:
        for line in run(dry_run=bool(args.dry_run), proof_group=frozenset(proof_ids), account_config=account_config):
            print(line)
    finally:
        _assumed_refusals.reset(token)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(f"refusal watcher: {str(error).splitlines()[0]}", file=sys.stderr)
        sys.exit(1)
