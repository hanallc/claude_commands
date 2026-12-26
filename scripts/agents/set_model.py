"""Set a staff role's model default and verify the change in each live pane."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import time
from contextlib import AbstractContextManager
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum, StrEnum
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast
from uuid import uuid4

from scripts.accounts import accounts, moves, refusals, role_map
from scripts.accounts.moves import (
    ModelPreview as ModelPreview, PreviewProfile, ProfileMemberResult, ProfileMoveResult as ProfileMoveResult,
    ProfileMoveScope as ProfileMoveScope, ProfileMoveTarget as ProfileMoveTarget,
    profile_submission_inputs as profile_submission_inputs,
)
from scripts.agents import remote, worker_lifecycle
from scripts.agents.profile_switch_journal import settings_from_profile
from scripts.agents.restart import (
    claude_account_model, claude_pane_profile, process_account_home,
    verify_live_pane_profile as verify_live_pane_profile,
)
from scripts.herdr import pane_reader, herdr
from scripts.lib import codex_models_cache, conf, main_publish, models_registry, operation_deadline, registry_rows, session_footer
from scripts.lib.atomic_file import AtomicDurabilityUnconfirmed
from scripts.lib.transcripts import open_transcript
from scripts.message import codex_daemon
from scripts.production import session_staff, staff, unit_lookup, worker_admission
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.production.session_pane import HerdrFailure

if TYPE_CHECKING:
    from scripts.agents import stop_resume

COMMAND = "set-model"
LOCAL_COMMAND = "_" + COMMAND + "-local"
ARGUMENTS = "ROLE [MODEL [EFFORT]]"
TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]*")
ROLE_KINDS: dict[str, staff.Kind] = {
    "producer": "producer",
    "unit": "unit",
    "showrunner": "showrunner",
    "worker": "worker",
}
DESIGN_TASKS: dict[staff.WorkerRole, str] = {"astra-designer": "designer", "astra-reviewer": "reviewer"}


@dataclass(frozen=True)
class Role:
    kind: staff.Kind
    worker_roles: tuple[staff.WorkerRole, ...] = ()


@dataclass(frozen=True)
class ScreenChecks:
    delay: float
    pane_timeout: float


def select_role(word: str) -> Role:
    singular = word.removesuffix("s")
    if singular == "director":
        singular = "unit"
    if singular == "implement":
        singular = "impl"
    if singular in ROLE_KINDS:
        return Role(ROLE_KINDS[singular])
    names: dict[str, staff.WorkerRole] = {DESIGN_TASKS.get(role, role): role for role in staff.WORKER_ROLES}
    if singular in names:
        return Role("worker", (names[singular],))
    raise ValueError(f"Unknown role {word}. Valid roles: {', '.join((*ROLE_KINDS, *names))}")


def role_rows(record: staff.StaffSnapshot, role: Role) -> list[staff.StaffRow]:
    return sorted(
        (row for row in staff.active(record, role.kind)
         if not row.awaits_legacy_removal
         and (not role.worker_roles
              or isinstance(row.role, staff.KnownWorkerRole) and row.role.value in role.worker_roles)),
        key=lambda row: (row.name, row.id),
    )


def _test_role_rows(record: staff.StaffSnapshot, role: Role) -> list[staff.StaffRow]:
    return sorted(
        (row for row in record.rows if is_test_kind(row.kind) and base_kind(row.kind) == role.kind
         and (not role.worker_roles
              or isinstance(row.role, staff.KnownWorkerRole) and row.role.value in role.worker_roles)),
        key=lambda row: (row.name, row.id),
    )


def _change(section: str, key: str, value: str) -> registry_rows.RowChange:
    return registry_rows.RowChange(section, key, f"{key}={value}")


class CodexRolloutResult(StrEnum):
    MATCH = "match"
    PENDING = "pending"
    SETTINGS_CONFLICT = "settings conflict"
    UNCONFIRMED = "unconfirmed"
    MIXED_INPUT = "input mixed with user text"


@dataclass(frozen=True)
class CodexRolloutCheck:
    result: CodexRolloutResult
    effort: str = ""


@dataclass(frozen=True)
class CodexRolloutOffset:
    complete_bytes: int
    partial_line: bool = False


@dataclass(frozen=True)
class CodexTranscriptCursor:
    thread: str
    home: Path
    offsets: dict[Path, CodexRolloutOffset]

    @classmethod
    def before_send(cls, client: herdr.Herdr, pane: str, identity: str) -> CodexTranscriptCursor:
        process = client.native_pane_process(pane, "codex", operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS))
        if process.current_identity != identity:
            raise HerdrFailure(f"{pane}: the conversation changed", "wrong_target")
        home = process_account_home(process.environment, "CODEX_HOME", "codex")
        try:
            source = worker_admission.codex_transcript_source(identity, home)
        except ValueError:
            return cls(identity, home, {})
        with open_transcript(source) as stream:
            offset = herdr.complete_transcript_offset(stream)
            position = CodexRolloutOffset(offset, stream.seek(0, io.SEEK_END) != offset)
            return cls(identity, home, {source: position})

    def check_settings(self, command: str, target: models_registry.LaunchSettings) -> CodexRolloutCheck:
        try:
            source = worker_admission.codex_transcript_source(self.thread, self.home)
        except ValueError:
            return CodexRolloutCheck(CodexRolloutResult.PENDING)
        position = self.offsets.get(source, CodexRolloutOffset(0))
        if self.offsets and (source not in self.offsets or
                             (source.suffix != ".zst" and source.stat().st_size < position.complete_bytes)):
            raise ValueError("unconfirmed: the Codex rollout changed during submission")
        result = CodexRolloutCheck(CodexRolloutResult.PENDING)
        saw_user_prompt = False
        started_before_send = position.partial_line
        for row in worker_admission.transcript_records(
                source, offset=position.complete_bytes,
                boundary=worker_admission.TranscriptRecordBoundary.COMPLETE_LINES_WITH_TAIL):
            if isinstance(row, worker_admission.IncompleteTranscriptTail):
                return CodexRolloutCheck(CodexRolloutResult.UNCONFIRMED if saw_user_prompt else CodexRolloutResult.PENDING)
            if isinstance(row, worker_admission.TornTranscriptRecord):
                raise ValueError("unconfirmed: the Codex rollout has a malformed record")
            if started_before_send:
                started_before_send = False
                continue
            raw = row.get("payload")
            if not isinstance(raw, dict):
                continue
            payload = cast(dict[str, object], raw)
            record_type = row.get("type")
            payload_type = payload.get("type")
            if ((record_type == "event_msg" and payload_type == "user_message")
                    or (record_type == "response_item" and payload_type == "message"
                        and payload.get("role") == "user")):
                if command in worker_admission.transcript_entry(row, set()):
                    return CodexRolloutCheck(CodexRolloutResult.MIXED_INPUT)
                saw_user_prompt = True
                continue
            if (record_type != "event_msg" or payload_type != "thread_settings_applied"
                    or payload.get("thread_id") != self.thread):
                continue
            snapshot = payload.get("thread_settings")
            settings = cast(dict[str, object], snapshot) if isinstance(snapshot, dict) else {}
            effort = settings.get("reasoning_effort")
            if (settings.get("model") == target.model and isinstance(effort, str) and effort
                    and (not target.effort or effort == target.effort)):
                result = CodexRolloutCheck(CodexRolloutResult.MATCH, effort)
            else:
                result = CodexRolloutCheck(CodexRolloutResult.SETTINGS_CONFLICT)
        return CodexRolloutCheck(CodexRolloutResult.UNCONFIRMED) if saw_user_prompt else result


def _wait_for_claude_model(client: herdr.Herdr, pane: str, terminal: str, identity: str,
                           wanted: session_footer.ScreenModel, interval: float, deadline: float, *, require_effort: bool) -> str:
    while time.monotonic() < deadline:
        try:
            current = claude_pane_profile(client, pane, terminal, identity)
        except (TimeoutError, HerdrFailure):
            if time.monotonic() >= deadline:
                break
            raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if current.model == wanted.model and (not require_effort or current.effort == wanted.effort):
            return ""
        time.sleep(min(interval, remaining))
    return "the screen did not confirm the model and effort" if require_effort else "the screen did not confirm the model"


def _codex_model_labels(home: Path, model: str) -> set[str]:
    try:
        catalog = codex_models_cache.read_models_cache(home / "models_cache.json", retry_delays=())
    except codex_models_cache.ModelsCacheUnreadable:
        return {model}
    slugs: dict[str, set[str]] = {}
    for item in cast(list[object], catalog["models"]):
        if isinstance(item, dict):
            entry = cast(dict[str, object], item)
            label, slug = entry.get("display_name"), entry.get("slug")
            if isinstance(label, str) and isinstance(slug, str):
                slugs.setdefault(label, set()).add(slug)
    return {model, *(label for label, matches in slugs.items() if matches == {model})}


def _codex_footer_matches(footer: tuple[str, ...], labels: set[str], effort: str) -> bool:
    fields = {field.strip() for line in footer for field in line.split("|")}
    return any(f"{label} {effort}{tier}" in fields for label in labels for tier in ("", " fast", " standard", " flex"))


def _update_codex(client: herdr.Herdr, pane: str, terminal: str, identity: str,
                  target: models_registry.LaunchSettings, checks: ScreenChecks) -> str:
    deadline = worker_lifecycle.effective_deadline(time.monotonic() + checks.pane_timeout)
    interval = checks.delay or herdr.PANE_POLL_SECONDS
    command = f"/model {target.model}"
    if target.effort:
        command += f" --reasoning={target.effort}"
    transcript = CodexTranscriptCursor.before_send(client, pane, identity)
    labels = _codex_model_labels(transcript.home, target.model)
    client.idle_command(pane, terminal, command, target=identity, codex=True, allow_working=True)
    footer_mismatch = False
    while time.monotonic() < deadline:
        result = transcript.check_settings(command, target).result
        if result in (CodexRolloutResult.MIXED_INPUT, CodexRolloutResult.UNCONFIRMED):
            return result.value
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
        if result is not CodexRolloutResult.MATCH:
            continue
        if time.monotonic() >= deadline:
            break
        try:
            footer = client.command_footer(pane, terminal, target=identity, codex=True)
        except TimeoutError:
            break
        except HerdrFailure:
            if time.monotonic() >= deadline:
                break
            raise
        if time.monotonic() >= deadline:
            break
        receipt = transcript.check_settings(command, target)
        result = receipt.result
        if result is CodexRolloutResult.MATCH:
            if time.monotonic() >= deadline:
                break
            footer_mismatch = not _codex_footer_matches(footer, labels, receipt.effort)
            if not footer_mismatch:
                return ""
            shown = accounts.codex_pane_models(client, pane, terminal, identity, transcript.home, footer)
            if time.monotonic() < deadline and shown == {session_footer.ScreenModel(target.model, receipt.effort)}:
                return ""
            continue
        if result is CodexRolloutResult.SETTINGS_CONFLICT:
            return CodexRolloutResult.UNCONFIRMED.value
        if result is not CodexRolloutResult.PENDING:
            return result.value
    return "the footer did not confirm the model and effort" if footer_mismatch else CodexRolloutResult.UNCONFIRMED.value


_CLAUDE_AUTO_RECEIPT = re.compile(r"^\s*(?:⎿\s*)?Effort level set to auto(?: \(this session only\))?(?: · .*)?\s*$", re.M)


def _reset_claude_effort(client: herdr.Herdr, pane: str, terminal: str, identity: str, model: str,
                         interval: float, deadline: float) -> str:
    screen = ("pane", "read", pane, "--source", "recent", "--lines", "200")
    before = len(_CLAUDE_AUTO_RECEIPT.findall(client.run(*screen)))
    client.idle_command(pane, terminal, "/effort auto", target=identity, codex=False, allow_working=True)
    while time.monotonic() < deadline:
        if len(_CLAUDE_AUTO_RECEIPT.findall(client.run(*screen))) > before:
            if claude_pane_profile(client, pane, terminal, identity).model == model:
                return ""
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    return "the pane did not confirm the native effort reset"


def update_pane(place: unit_lookup.Place, identity: str, target: models_registry.LaunchSettings,
                checks: ScreenChecks) -> str:
    client = herdr.Herdr(place.session)
    pane = place.pane
    with worker_lifecycle.operation_deadline(timeout=checks.pane_timeout) as deadline:
        terminal = client.command_terminal(pane)
        if target.kind == "codex":
            return _update_codex(client, pane, terminal, identity, target, checks)
        current = claude_pane_profile(client, pane, terminal, identity)
        wanted = session_footer.ScreenModel(session_footer.claude_model_key(target.model), target.effort)
        if target.effort and current == wanted:
            return ""
        interval = checks.delay or herdr.PANE_POLL_SECONDS
        if current.model != wanted.model:
            client.idle_command(pane, terminal, f"/model {target.model}", target=identity, codex=False, allow_working=True)
            problem = _wait_for_claude_model(client, pane, terminal, identity, wanted, interval, deadline,
                                             require_effort=False)
            if problem:
                return problem
        if not target.effort:
            return _reset_claude_effort(client, pane, terminal, identity, wanted.model, interval, deadline)
        client.idle_command(pane, terminal, f"/effort {target.effort}", target=identity, codex=False, allow_working=True)
        return _wait_for_claude_model(client, pane, terminal, identity, wanted, interval, deadline, require_effort=True)


class SessionState(StrEnum):
    PANE = "pane"
    ABSENT = "absent"
    UNKNOWN = "unknown"
    NO_PANE = "no pane"
    MOVING = "moving"
    CONFIRMED = "confirmed"
    FAILED = "failed"


@dataclass(frozen=True)
class SessionResult:
    state: SessionState
    reason: str = ""
    account: str = ""
    short_reason: str = ""


def _short_reason_key(identity: staff.StaffId) -> str:
    """Name the separate field of the short reason. A caller that does not know this field ignores it."""
    return f"{identity}:short_reason"


def _moving_sessions(rows: list[staff.StaffRow]) -> dict[staff.StaffId, SessionResult]:
    return {identity: SessionResult(SessionState.MOVING, "an account move of this unit runs")
            for identity in moves.read_moving_staff_ids([row.id for row in rows])}


def _observe_with_moves(rows: list[staff.StaffRow]) -> dict[staff.StaffId, unit_lookup.LabeledSession | SessionResult]:
    moving = _moving_sessions(rows)
    return _observe([row for row in rows if row.id not in moving]) | moving


def _with_move_cause(row: staff.StaffRow, result: SessionResult) -> SessionResult:
    if result.state in (SessionState.CONFIRMED, SessionState.PANE, SessionState.MOVING):
        return result
    return _moving_sessions([row]).get(row.id, result)


def _observe(rows: list[staff.StaffRow]) -> dict[staff.StaffId, unit_lookup.LabeledSession | SessionResult]:
    if not rows:
        return {}
    try:
        observed = unit_lookup.observed_session_labels(probe_address=False)
        daemons = codex_daemon.read_daemons(os.environ)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return {row.id: SessionResult(SessionState.UNKNOWN, str(error)) for row in rows}
    daemon_ids: set[str] = set()
    daemon_problems: list[str] = []
    for daemon in daemons:
        if isinstance(daemon.sessions, codex_daemon.DaemonUnreadable):
            daemon_problems.append(f"could not read the Codex daemon at {daemon.owner.socket}: {daemon.sessions.reason}")
        else:
            daemon_ids.update(session.thread_id for session in daemon.sessions)
    results: dict[staff.StaffId, unit_lookup.LabeledSession | SessionResult] = {}
    for row in rows:
        owner = observed.checked_conversation(row.current_session)
        if isinstance(owner, unit_lookup.ProvedLiveUnit) and isinstance(owner.owner, unit_lookup.LabeledSession):
            results[row.id] = owner.owner
        elif row.current_session in daemon_ids or isinstance(owner, unit_lookup.ProvedLiveUnit):
            results[row.id] = SessionResult(SessionState.NO_PANE, "the live session has no herdr pane")
        elif isinstance(owner, unit_lookup.UnknownUnit):
            results[row.id] = SessionResult(SessionState.UNKNOWN, owner.reason)
        elif daemon_problems:
            results[row.id] = SessionResult(SessionState.UNKNOWN, daemon_problems[0])
        else:
            results[row.id] = SessionResult(SessionState.ABSENT)
    return results


def _claude_selection(pane: unit_lookup.LabeledSession, owner: unit_lookup.LiveClaude,
                      target: models_registry.LaunchSettings) -> models_registry.LaunchSettings:
    try:
        process = herdr.Herdr(pane.place.session).native_pane_process(
            pane.place.pane, "claude", operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS))
        if process.current_identity != owner.session_id:
            raise ValueError("the process changed conversations")
        if isinstance(pane.generation, session_staff.ProvedProcessGeneration) and (
                pane.generation.pid != owner.pid or pane.generation.started != process.started):
            raise ValueError("the pane process changed")
        config_dir = process.environment.get("CLAUDE_CONFIG_DIR")
        if not config_dir:
            home = Path(process.environment.get("HOME", ""))
            if not home.is_absolute():
                raise ValueError("the process home is unknown")
            config_dir = str(home / ".claude")
        if not Path(config_dir).is_absolute():
            raise ValueError("the process configuration directory is unknown")
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        operation_deadline.check()
        raise ValueError(f"the selected pane's Claude account is unresolved: {error}") from error
    return target._replace(model=claude_account_model(target.model, Path(config_dir), operation_deadline.remaining()))


def _apply(row: staff.StaffRow, pane: unit_lookup.LabeledSession, target: models_registry.LaunchSettings,
           checks: ScreenChecks) -> SessionResult:
    owner = pane.claude
    kind = "claude" if isinstance(owner, unit_lookup.LiveClaude) else "codex"
    if kind != target.kind:
        return SessionResult(SessionState.FAILED, f"the session runs {kind.title()}. {target.model} requires {target.kind.title()}.")
    try:
        with worker_lifecycle.operation_deadline(timeout=checks.pane_timeout):
            if isinstance(owner, unit_lookup.LiveClaude):
                target = _claude_selection(pane, owner, target)
            problem = update_pane(pane.place, row.current_session, target, checks)
            if problem:
                return SessionResult(SessionState.FAILED, problem)
            operation_deadline.check()
    except TimeoutError:
        return SessionResult(SessionState.FAILED, "the pane exceeded its update deadline")
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        return SessionResult(SessionState.FAILED, str(error))
    return SessionResult(SessionState.CONFIRMED)


def _apply_if_live(row: staff.StaffRow, pane: unit_lookup.LabeledSession, target: models_registry.LaunchSettings,
                   checks: ScreenChecks) -> SessionResult:
    """Report a session as absent when its pane closed after the first observation."""
    result = _apply(row, pane, target, checks)
    if result.state is SessionState.FAILED:
        current = _observe([row])[row.id]
        if isinstance(current, SessionResult) and current.state is SessionState.ABSENT:
            return current
    return result


def _checks(settings: conf.ConfigRead) -> ScreenChecks:
    return ScreenChecks(settings.number("screen_wait_seconds"), settings.number("pane_timeout_seconds"))


def _peer_results(rows: list[staff.StaffRow], command: list[str], allowed: tuple[SessionState, ...], *,
                  limit: remote.RemoteCallLimit = remote.STANDARD_TIME_LIMIT) -> dict[staff.StaffId, SessionResult]:
    if not rows:
        return {}
    identities = [value for row in rows for value in (row.id, row.current_session)]
    status, reply = remote.run_remote([LOCAL_COMMAND, *command, *identities], limit=limit)
    host = remote.other_machine()
    payload: dict[str, object] = {}
    error = ""
    for line in reply.splitlines():
        try:
            fields = cast(object, json.loads(line))
            if not isinstance(fields, dict):
                raise ValueError("expected session results")
            payload.update(cast(dict[str, object], fields))
        except ValueError as problem:
            error = f"invalid reply from {host}: {problem}"
    if status and not error:
        error = f"could not check {host}: exit {status}"
    results: dict[staff.StaffId, SessionResult] = {}
    for row in rows:
        match payload.get(row.id):
            case [str() as state, str() as reason, str() as account] if command[0] in ("prove-profile", "move-account") and state in allowed:
                short = payload.get(_short_reason_key(row.id))
                results[row.id] = SessionResult(SessionState(state), reason, account, short if isinstance(short, str) else "")
            case [str() as state, str() as reason] if state in allowed:
                results[row.id] = SessionResult(SessionState(state), reason)
            case _:
                results[row.id] = SessionResult(
                    SessionState.UNKNOWN, error or f"{host} did not report a result for the session")
    return results


def on_remote(arguments: list[str]) -> int:
    """Observe or update the specified conversations on this host."""
    prove = False
    destination = operation = source = ""
    match arguments:
        case ["move-account", "claude" | "codex" as family, model, effort, destination, operation, source,
              identity, conversation]:
            identities = [identity, conversation]
            target = models_registry.LaunchSettings(family, model, effort, "")
            prove = True
        case ["observe", *identities]:
            target = None
        case ["apply" | "prove-profile" as action, "claude" | "codex" as family, model, effort, *identities] if (
                TOKEN.fullmatch(model) and (not effort or TOKEN.fullmatch(effort))):
            target = models_registry.LaunchSettings(family, model, effort, "")
            prove = action == "prove-profile"
        case _:
            raise ValueError("invalid remote model request")
    record = staff.initial_snapshot()
    rows: list[staff.StaffRow] = []
    results: dict[staff.StaffId, SessionResult] = {}
    for staff_id, conversation in zip(identities[::2], identities[1::2], strict=True):
        identity = staff.StaffId(staff_id)
        row = record.by_id(identity)
        if row is None or row.awaits_legacy_removal or row.current_session != conversation:
            results[identity] = SessionResult(SessionState.UNKNOWN, "the staff conversation changed or is unavailable")
        else:
            rows.append(row)
    observed = _observe_with_moves(rows)
    checks = _checks(conf.read("set_model"))
    for row in rows:
        owner = observed[row.id]
        if prove and target is not None:
            if destination and isinstance(owner, unit_lookup.LabeledSession):
                results[row.id] = _move_peer_account(row, record, owner, target, destination, operation, source)
            else:
                results[row.id] = _prove_profile_pane(row, owner, target)
        elif isinstance(owner, unit_lookup.LabeledSession):
            results[row.id] = SessionResult(SessionState.PANE) if target is None else _apply_if_live(row, owner, target, checks)
        else:
            results[row.id] = owner
        results[row.id] = _with_move_cause(row, results[row.id])
        if target is not None:
            result = results.pop(row.id)
            fields = [result.state, result.reason, result.account] if prove else [result.state, result.reason]
            reply: dict[str, object] = {row.id: fields}
            if result.short_reason:
                reply[_short_reason_key(row.id)] = result.short_reason
            print(json.dumps(reply), flush=True)
    if results:
        print(json.dumps({identity: [result.state, result.reason] for identity, result in results.items()}), flush=True)
    return 0


def _update_sessions(rows: list[staff.StaffRow], target: models_registry.LaunchSettings, checks: ScreenChecks
                     ) -> dict[staff.StaffId, SessionResult]:
    local = _observe_with_moves(rows)
    results = {identity: result for identity, result in local.items()
               if isinstance(result, SessionResult) and result.state is SessionState.MOVING}
    unchecked = [row for row in rows if row.id not in results]
    peer = _peer_results(unchecked, ["observe"],
                         (SessionState.PANE, SessionState.NO_PANE, SessionState.ABSENT, SessionState.UNKNOWN,
                          SessionState.MOVING))
    remote_rows: list[staff.StaffRow] = []
    for row in unchecked:
        here, there = local[row.id], peer[row.id]
        if there.state is SessionState.MOVING:
            result = there
        elif isinstance(here, unit_lookup.LabeledSession):
            if there.state == SessionState.PANE:
                result = SessionResult(SessionState.FAILED, "both hosts report a pane for the conversation")
            else:
                result = _apply_if_live(row, here, target, checks)
        elif there.state == SessionState.PANE:
            remote_rows.append(row)
            continue
        elif here.state == SessionState.NO_PANE:
            result = here
        elif here.state == SessionState.UNKNOWN and there.state != SessionState.NO_PANE:
            result = here
        else:
            result = there
        results[row.id] = _with_move_cause(row, result)
    applied = _peer_results(remote_rows, ["apply", target.kind, target.model, target.effort],
                            (SessionState.CONFIRMED, SessionState.FAILED, SessionState.UNKNOWN,
                             SessionState.ABSENT, SessionState.NO_PANE, SessionState.MOVING), limit={"kind": "while link alive"})
    results.update((row.id, _with_move_cause(row, applied[row.id])) for row in remote_rows)
    return results


def _write_default(configuration: models_registry.RegistryEditBase, after: str, description: str,
                   edit_latest: Callable[[str], str] | None = None) -> models_registry.SavedRegistry | str:
    """Return a folder sync warning for the caller to check against the registry."""
    path = configuration.path
    try:
        if edit_latest is None:
            return models_registry.save_registry(path, configuration.text, after, description)
        return models_registry.save_registry(path, configuration.text, after, description, edit_latest=edit_latest)
    except AtomicDurabilityUnconfirmed as error:
        filename = cast(str | Path | None, error.filename)
        if filename and Path(filename).resolve() != path.resolve():
            raise
        return f"Saved locally. Publication skipped. {error}"


def _check_saved_default(configuration: models_registry.RegistryEditBase,
                         owners: tuple[models_registry.RoleDefaultOwner, ...], target: models_registry.LaunchSettings) -> None:
    """Resolve the defaults from disk after publication or a folder sync failure."""
    text = configuration.path.read_text(encoding="utf-8")
    latest = configuration._replace(text=text, rows=registry_rows.configuration_rows(text))
    cache: models_registry.ProfileSettingsCache = {}
    for owner in owners:
        actual = models_registry.resolve_owned_profile(owner, latest, cache=cache).settings
        if _profile_values(actual) != _profile_values(target):
            raise ValueError("The role default has a different value after the save.")


def _save(configuration: models_registry.RegistryEditBase, changes: tuple[registry_rows.RowChange, ...],
          owners: tuple[models_registry.RoleDefaultOwner, ...], target: models_registry.LaunchSettings,
          description: str, *, report_receipt: bool = True) -> bool:
    """Save the role default with ordinary publication."""
    before = configuration.text
    after = registry_rows.replay(before, list(changes), False)
    if registry_rows.values(before) == registry_rows.values(after):
        return True
    label = "role default"
    try:
        saved = _write_default(configuration, after, description)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{label}: local save failed: {error}", file=sys.stderr)
        print(f"{label}: publication skipped", file=sys.stderr)
        return False
    if isinstance(saved, str) or (len(owners) == 1 and owners[0].key in ("designer.model", "reviewer.model")):
        try:
            _check_saved_default(configuration, owners, target)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{label}: {error}", file=sys.stderr)
            return False
    if isinstance(saved, str):
        print(f"{label}: {saved}", file=sys.stderr)
        return True
    if report_receipt or saved.publication == models_registry.RegistryPublication.UNCONFIRMED:
        return _report_default_save(saved)
    return True


def _report_default_save(saved: models_registry.SavedRegistry) -> bool:
    label = "role default"
    local = "saved locally" if saved.changed else "local rows are current"
    print(f"{label}: {local}", file=sys.stderr)
    detail = f": {saved.detail}" if saved.detail else ""
    print(f"{label}: publication {saved.publication}{detail}", file=sys.stderr)
    return saved.publication != models_registry.RegistryPublication.UNCONFIRMED


def _default_edit(role: Role, model: str, target: models_registry.LaunchSettings,
                  configuration: models_registry.RegistryEditBase,
                  ) -> tuple[tuple[models_registry.RoleDefaultOwner, ...], tuple[registry_rows.RowChange, ...]]:
    names: tuple[str, ...] = (role.kind,)
    if role.kind == "worker":
        passes = staff.ORDINARY_WORKER_ROLES if target.kind == "claude" else staff.WORKER_ROLES
        names = role.worker_roles or passes
    owners: list[models_registry.RoleDefaultOwner] = []
    record = staff.StaffSnapshot(())
    for name in names:
        owner = models_registry.resolve_profile_owner(name, "", record)
        assert isinstance(owner, models_registry.RoleDefaultOwner)
        owners.append(owner)
    changes = [_change("roles", owner.key, f"{target.kind}:{model}:{target.effort}") for owner in owners]
    return tuple(owners), tuple(models_registry.role_profile_changes(configuration.text, changes))


def _apply_default(role_name: str, role: Role, model: str, target: models_registry.LaunchSettings,
                   configuration: models_registry.RegistryEditBase, record: staff.StaffSnapshot, *,
                   revalidate: bool = False) -> int:
    rows = [row for row in role_rows(record, role) if not row.is_document_worker]
    if role.kind == "worker" and target.kind == "claude":
        names = role.worker_roles or staff.ORDINARY_WORKER_ROLES
        rows = [row for row in rows if isinstance(row.role, staff.KnownWorkerRole) and row.role.value in names]
    if role.kind in ("producer", "unit", "showrunner", "worker") and any(
            item.section == "roles" and models_registry.is_named_profile_key(item.key, role.kind)
            for item in configuration.rows):
        rows = [row for row in rows if not _has_named_profile(row, record, configuration)]
    owners, changes = _default_edit(role, model, target, configuration)
    rows, left_out = _without_locked_rows(rows, target.kind)
    if revalidate:
        edit = models_registry.prepare_group_profile_edit(owners, configuration, changes, role=role.kind)
        registry_ok = _report_default_save(models_registry.apply_group_profile_edit(edit))
        if not registry_ok:
            return 1
    else:
        registry_ok = _save(configuration, changes, owners, target, f"Set {role_name} to {model} {target.effort}")
    saved_at = datetime.now(timezone.utc)
    results = _update_sessions(rows, target, _checks(conf.read("set_model")))
    moves_after_save: set[staff.StaffId] = set()
    if registry_ok and role.kind == "unit" and target.kind == "claude" and configuration.path == models_registry.registry_path():
        # The move records the member start before it stops or resumes the prior session.
        moves_after_save = moves.read_moving_staff_ids(
            [identity for identity, result in results.items() if result.state is SessionState.MOVING],
            scope=moves.LocalMovesStartedAfter(saved_at))
    failed = False
    for row in rows:
        result = results[row.id]
        if result.state not in (SessionState.CONFIRMED, SessionState.ABSENT):
            failed = True
            reason = ("the account move uses the new model and effort if it restarts this unit"
                      if row.id in moves_after_save else result.reason)
            print(f"{row.name}: {reason}")
    for text in left_out:
        print(text)
    if failed or not registry_ok:
        return 1
    print("100 percent")
    return 0


def _without_locked_rows(rows: list[staff.StaffRow], family: str) -> tuple[list[staff.StaffRow], list[str]]:
    """Leave out each unit that delivers mail for another family, and say why."""
    locks = {row.id: staff.delivery_locks(row, leaving_for=family) for row in rows}
    return ([row for row in rows if not locks[row.id]], [lock.left_out for row in rows for lock in locks[row.id]])


def _has_named_profile(row: staff.StaffRow, record: staff.StaffSnapshot,
                       configuration: models_registry.RegistryEditBase) -> bool:
    if base_kind(row.kind) == "worker" and (not isinstance(row.role, staff.KnownWorkerRole) or row.role.value in DESIGN_TASKS):
        return False
    owner = models_registry.resolve_profile_owner(base_kind(row.kind), row.id, record)
    return isinstance(owner, models_registry.EnrolledProfileOwner) and models_registry.has_named_profile(owner, configuration)


class NoSavedPreview(Enum):
    """A first request has no saved preview."""

    CURRENT = "current"


def _member_settings(row: staff.StaffRow, owner: models_registry.ProfileOwner,
                     configuration: models_registry.LaunchModelConfiguration | models_registry.RegistryEditBase,
                     saved_preview: ModelPreview | NoSavedPreview = NoSavedPreview.CURRENT) -> models_registry.LaunchSettings:
    """Read the settings for the program of the conversation, then its open move or saved launch."""
    from scripts.agents import member_launch

    family = models_registry.member_family(row)
    try:
        return models_registry.resolve_owned_profile(owner, configuration, requested_family=family).settings
    except models_registry.MissingRoleModel:
        if family == "assigned" or row.kind not in staff.LIVE_SWITCH_KINDS:
            raise
        if not isinstance(saved_preview, NoSavedPreview) and saved_preview["actual_profile"]["family"] == family:
            return settings_from_profile(saved_preview["actual_profile"])
        saved = member_launch.saved_launch_settings(row, family)
        if isinstance(saved, member_launch.NoSavedSettings):
            raise
        return saved


@dataclass(frozen=True)
class ModelRequest:
    role: str
    model: str
    effort: str
    account: str
    request_id: str
    remove_override: bool


def _profile_values(settings: models_registry.LaunchSettings) -> PreviewProfile:
    return PreviewProfile(family=settings.kind, model=settings.model, effort=settings.effort)


def _profile_preview(request: ModelRequest, role: Role, owner: models_registry.ProfileOwner,
                     actual: models_registry.LaunchSettings, desired: models_registry.LaunchSettings,
                     key: str, source: str,
                     configuration: models_registry.RegistryEditBase, *, preserved_account: str = "",
                     actual_account: str = "", pilot: bool = False, scheduled: bool = False,
                     saved_preview: ModelPreview | NoSavedPreview = NoSavedPreview.CURRENT, test_scope: bool = False) -> ModelPreview:
    """Resolve the requested profile and account against frozen inputs."""
    ad_hoc = request.role in DESIGN_TASKS.values()
    test_role = test_scope or (isinstance(owner, models_registry.EnrolledProfileOwner) and is_test_kind(owner.kind))
    account, reason, account_revision = "", "", ""
    if not ad_hoc:
        group: role_map.ClaudeGroup = (
            "units" if role.kind == "unit" else "producers" if role.kind == "producer" else "showrunners")
        try:
            routes = accounts.read_authoritative_role_map()
            if not test_role:
                routes = replace(routes, test=role_map.TestAccounts())
            account_revision = role_map.encode_role_map(replace(routes, upcoming_moves=()))
            first = isinstance(saved_preview, NoSavedPreview)
            before_family = actual.kind if first else saved_preview["actual_profile"]["family"]
            destination = desired if first else settings_from_profile(saved_preview["profile"])
            if test_role:
                selected = accounts.profile_preview_account(routes, desired.kind, group, requested=request.account,
                                                            test_role=True).label
                if scheduled:
                    _ = accounts.scheduled_profile_destination(selected, destination.kind)
                elif pilot and request.account and before_family != destination.kind:
                    _ = _pilot_profile_account(selected, destination, configuration)
                account = selected
            elif isinstance(owner, models_registry.EnrolledProfileOwner) and request.account:
                if request.account != actual_account:
                    _check_worker_account(role, routes, desired.kind, request.account)
                account = _pilot_profile_account(request.account, destination, configuration)
            elif scheduled:
                account = accounts.scheduled_profile_destination(request.account, destination.kind)
            elif pilot and request.account and before_family != destination.kind:
                account = _pilot_profile_account(request.account, destination, configuration)
            else:
                try:
                    account = preserved_account or accounts.profile_preview_account(
                        routes, desired.kind, group, requested=request.account, claude_worker=role.kind == "worker").label
                except accounts.AccountsError:
                    if not pilot or not request.account:
                        raise
                    account = _pilot_profile_account(request.account, destination, configuration)
        except accounts.AccountsError as error:
            reason = str(error)
    preview = ModelPreview(
        role=request.role, key=key, source=source,
        account=account, requested_account=request.account, account_verified=bool(account), eligible=ad_hoc or bool(account),
        reason=reason, actual_profile=_profile_values(actual), profile=_profile_values(desired),
        revision=configuration.revision, request_id=request.request_id, preview_id="")
    if actual_account:
        preview["actual_account"] = actual_account
    if pilot and ad_hoc and isinstance(owner, models_registry.RoleDefaultOwner):
        preview["revision"] = _document_revision(configuration.text, key)
    fields: list[object] = [preview, request.model, request.effort]
    if scheduled:
        fields.append("scheduled")
    if isinstance(owner, (models_registry.AdHocProfileOwner, models_registry.EnrolledProfileOwner)):
        enrolled = isinstance(owner, models_registry.EnrolledProfileOwner)
        preview["member"] = owner.name
        preview["owner"] = owner.staff_id if enrolled else ""
        preview["remove_override"] = request.remove_override
        fields.append(owner.enrollment_revision if enrolled else "")
    fields.append(account_revision)
    token = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    preview["preview_id"] = sha256(token.encode()).hexdigest()
    return preview


def _check_worker_account(role: Role, routes: role_map.RoleMap, family: staff.NativeFamily, label: str) -> None:
    if role.kind == "worker" and family == "codex" and label != routes.workers:
        raise accounts.AccountsError(moves.worker_account_refusal(label, routes.workers))


def _pilot_profile_account(label: str, desired: models_registry.LaunchSettings,
                           configuration: models_registry.ConfigurationSources) -> str:
    known = refusals.registry_families(models_registry.parse_registry(configuration.text))
    ready = accounts.profile_account_capacity(desired.kind, desired.model, known, datetime.now(timezone.utc))
    if any(row.label == label for row in ready.choices):
        return label
    raise accounts.AccountsError(accounts.no_capacity_refusal(label, desired.model))


def _report_profile_save(saved: models_registry.SavedRegistry, preview: ModelPreview) -> int:
    if saved.publication == models_registry.RegistryPublication.UNCONFIRMED:
        raise ValueError(f"{preview['key']}: publication unconfirmed: {saved.detail}")
    print(json.dumps(preview, sort_keys=True))
    return 0


def _removal_binding(request: ModelRequest, owner: models_registry.ProfileOwner,
                     configuration: models_registry.RegistryEditBase, key: str) -> str:
    if isinstance(owner, models_registry.EnrolledProfileOwner):
        member = owner.staff_id
    elif isinstance(owner, models_registry.AdHocProfileOwner):
        member = owner.name
    else:
        raise ValueError("removing an override requires a named profile")
    identity = json.dumps((request.role, request.request_id, str(configuration.path.resolve()), key, member))
    return f"{key}:{sha256(identity.encode()).hexdigest()}:"


def _removal_target(request: ModelRequest, owner: models_registry.ProfileOwner,
                    configuration: models_registry.RegistryEditBase, preview_id: str
                    ) -> models_registry.SelectProfileOverride | models_registry.RemoveProfileOverride:
    if not preview_id:
        return models_registry.REMOVE_PROFILE_OVERRIDE
    key = preview_id.partition(":")[0]
    binding = _removal_binding(request, owner, configuration, key)
    if not preview_id.startswith(binding) or not re.fullmatch("[a-f0-9]{64}", preview_id.removeprefix(binding)):
        raise ValueError("the preview is stale or belongs to a different request")
    return models_registry.RemoveProfileOverride(registry_rows.parse_role_address(key).encoded())


def _publish_named_edit(edit: models_registry.ConditionalProfileEdit, profile_role: str, *,
                        submission: moves.ProfileSubmission | None = None) -> models_registry.SavedRegistry:
    owner = edit.owner
    if not isinstance(owner, (models_registry.AdHocProfileOwner, models_registry.EnrolledProfileOwner)):
        raise ValueError("the edit requires a named profile")
    selector = owner.staff_id if isinstance(owner, models_registry.EnrolledProfileOwner) else owner.name
    def current_owner() -> models_registry.ProfileOwner:
        return (models_registry.resolve_profile_owner(profile_role, selector, staff.initial_snapshot())
                if isinstance(owner, models_registry.EnrolledProfileOwner) else owner)

    saved = models_registry.apply_profile_edit(edit, current_owner)
    if saved.publication == models_registry.RegistryPublication.UNCONFIRMED:
        raise ValueError(f"{edit.key}: publication unconfirmed: {saved.detail}")
    if submission is not None and saved.commit_id is not None:
        moves.save_profile_publication(submission, saved.commit_id)
    return saved


def _apply_named_edit(edit: models_registry.ConditionalProfileEdit, profile_role: str, preview: ModelPreview,
                      record: staff.StaffSnapshot, *, report: bool = True,
                      submission: moves.ProfileSubmission | None = None) -> int:
    _ = _publish_named_edit(edit, profile_role, submission=submission)
    if report:
        print(json.dumps(preview, sort_keys=True))
    owner = edit.owner
    if not isinstance(owner, models_registry.EnrolledProfileOwner):
        return 0
    row = record.by_id(staff.StaffId(owner.staff_id))
    if row is not None:
        if not edit.result.settings.effort and not preview.get("remove_override", False):
            print(f"{row.name}: the profile uses native effort on the next start.", file=sys.stderr)
            return 0
        results = _update_sessions([row], edit.result.settings, _checks(conf.read("set_model")))
        result = results[row.id]
        if result.state not in (SessionState.CONFIRMED, SessionState.ABSENT):
            print(f"{row.name}: {result.reason}", file=sys.stderr)
            return 1
    return 0


def _validate_profile_target(scope: ProfileMoveScope, target: ProfileMoveTarget) -> None:
    model, effort, account, remove_override = target.model, target.effort, target.account, target.remove_override
    if remove_override:
        if not scope.member or model or effort or account:
            raise ValueError("--remove-override needs --member and accepts no model, effort or account")
    else:
        if not TOKEN.fullmatch(model) or not TOKEN.fullmatch(effort):
            raise ValueError("model and effort must be single names")


def _profile_role(role_name: str) -> tuple[Role, str]:
    name = role_name.removesuffix("s")
    return select_role(role_name), name if name in DESIGN_TASKS.values() else ""


@dataclass(frozen=True)
class PreparedProfileMove:
    preview: ModelPreview
    role: Role
    profile_role: str
    ad_hoc_role: str
    settings: models_registry.LaunchSettings
    configuration: models_registry.RegistryEditBase
    record: staff.StaffSnapshot
    edit: models_registry.ConditionalProfileEdit | None
    already_removed: bool
    members: tuple[PreparedProfileMember, ...]
    pilot: bool = False


@dataclass(frozen=True)
class PreparedProfileMember:
    row: staff.StaffRow
    edit: models_registry.ConditionalProfileEdit
    profile_role: str
    result: ProfileMemberResult


def _member_preview(row: staff.StaffRow, actual: models_registry.LaunchSettings,
                    target: models_registry.LaunchSettings, preview: ModelPreview) -> ProfileMemberResult:
    before = _profile_values(actual)
    family = actual.kind
    actual_account = preview.get("actual_account", "") or _profile_member_account(row, family)
    keeps_account = not is_test_kind(row.kind) and family == target.kind and not preview["requested_account"]
    return ProfileMemberResult(member=row.name, owner=row.id,
                               account=(actual_account or preview["account"]) if keeps_account else preview["account"],
                               actual_profile=before, actual_account=actual_account,
                               profile=_profile_values(target), eligible=preview["eligible"], reason=preview["reason"],
                               revision=preview["revision"], operation_id="", status="preview")


def _preview_key(key: str) -> str:
    try:
        role_key = registry_rows.parse_role_key(key)
    except ValueError:
        return key
    return registry_rows.role_write_address(role_key)[1]


def _require_continuing_profile_member(record: staff.StaffSnapshot, member: str, role: Role) -> None:
    if member and role.kind == "worker":
        selected = record.resolve_member_reference(member)
        if isinstance(selected, staff.StaffRow) and selected.is_document_worker:
            assert isinstance(selected.job_binding, staff.DocumentJobBinding)
            raise ValueError(f"{selected.name}: the active document job keeps its saved profile\n" +
                             "The job receipt records the model, effort, and account for this launch. " +
                             f"Run `/set_model {selected.job_binding.role} MODEL EFFORT` for future role assignments.")


def _prepare_profile_move(selection: ProfileMoveScope, desired: ProfileMoveTarget, request_id: str,
                          preview_id: str = "", *, test_worker_group: bool = True,
                          member_record: staff.StaffSnapshot | None = None, pilot: bool = False,
                          scheduled: bool = False, saved_preview: ModelPreview | NoSavedPreview = NoSavedPreview.CURRENT) -> PreparedProfileMove:
    role, ad_hoc_role = _profile_role(selection.role)
    member = selection.member
    model, effort, account, remove_override = desired.model, desired.effort, desired.account, desired.remove_override
    configuration = models_registry.preview_snapshot({**os.environ, models_registry.OPERATION_ENVIRONMENT[1]: ""})
    pilot_role = pilot and not member
    pilot_workers = pilot_role and selection.role == "worker"
    saved_members = (frozenset(item["owner"] for item in saved_preview.get("members", ()))
                     if pilot_role and not isinstance(saved_preview, NoSavedPreview) else None)
    scope = ad_hoc_role or next(iter(role.worker_roles), role.kind)
    profile_role = "impl" if scope == "worker" and not member else scope
    group_scope = not member and not ad_hoc_role and (
        pilot_role or (test_worker_group and role.kind == "worker" and bool(request_id)))
    record = member_record if member_record is not None else (
        staff.initial_snapshot() if member or group_scope else staff.StaffSnapshot(()))
    if not ad_hoc_role:
        _require_continuing_profile_member(record, member, role)
    owner = models_registry.resolve_profile_owner(profile_role, member, record)
    if isinstance(owner, models_registry.AdHocProfileOwner) and not is_test_member_name(owner.name, record):
        raise ValueError(f"{owner.name}: --member requires a test role")
    enrolled = record.by_id(staff.StaffId(owner.staff_id)) if isinstance(owner, models_registry.EnrolledProfileOwner) else None
    actual = (_member_settings(enrolled, owner, configuration, saved_preview) if enrolled is not None
              else models_registry.resolve_owned_profile(owner, configuration).settings)
    request = ModelRequest(scope, model, effort, account, request_id, remove_override)
    edit = None
    already_removed = False
    if remove_override:
        removal = _removal_target(request, owner, configuration, preview_id)
        edit = models_registry.prepare_profile_edit(profile_role, owner, "", configuration, removal)
        target = edit.result.settings
        already_removed = isinstance(removal, models_registry.RemoveProfileOverride) and not any(
            row.section == "roles" and row.key == removal.key for row in configuration.rows)
    else:
        target = models_registry.requested_model(model, effort, configuration)
        if member:
            edit = models_registry.prepare_profile_edit(profile_role, owner, "", configuration,
                models_registry.role_profile(target.kind, model, effort))
            target = edit.result.settings
    profile_key = edit.key if edit is not None else owner.key
    source_key = edit.result.key if edit is not None else profile_key
    key = edit.rows.changes[-1].key if edit is not None else _preview_key(profile_key)
    source = key if source_key == profile_key else _preview_key(source_key)
    native_family = actual.kind
    for lock in staff.delivery_locks(enrolled, leaving_for=target.kind) if enrolled is not None else ():
        raise ValueError(lock.refusal)
    if enrolled is not None and not is_test_kind(enrolled.kind):
        if scheduled:
            raise ValueError("Only test members can schedule a move.")
    actual_account = _profile_member_account(enrolled, native_family) if enrolled is not None else ""
    pin = (_profile_removal_pin(enrolled, target.kind) if remove_override and enrolled is not None
           and not is_test_kind(enrolled.kind) and native_family == target.kind else "")
    if not pin and not account and native_family == target.kind:
        pin = actual_account
    preview = _profile_preview(request, role, owner, actual, target, key, source, configuration,
                               preserved_account=pin, actual_account=actual_account, pilot=pilot, scheduled=scheduled,
                               saved_preview=saved_preview, test_scope=group_scope and not pilot_role)
    if remove_override:
        preview["preview_id"] = _removal_binding(request, owner, configuration, key) + preview["preview_id"]
    members: list[PreparedProfileMember] = []
    if enrolled is not None and edit is not None:
        members.append(PreparedProfileMember(enrolled, edit, profile_role,
                                             _member_preview(enrolled, actual, target, preview)))
    elif group_scope:
        for row in _test_role_rows(record, role):
            if not moves.is_test_profile_member(row, profile_role if pilot_role and not pilot_workers else "worker"):
                continue
            member_role = profile_role if pilot_role and not pilot_workers else "worker"
            member_owner = models_registry.resolve_profile_owner(member_role, row.id, record)
            current = models_registry.resolve_owned_profile(member_owner, configuration,
                requested_family=models_registry.member_family(row))
            if saved_members is not None and row.id not in saved_members:
                continue
            if pilot_role and not pilot_workers and saved_members is None and current.key == member_owner.key:
                continue
            member_edit = models_registry.prepare_profile_edit(member_role, member_owner, "", configuration,
                models_registry.role_profile(target.kind, model, effort))
            member_preview = (_profile_preview(request, role, member_owner, current.settings, member_edit.result.settings,
                                               key, source, configuration, test_scope=True) if pilot_role else preview)
            result = _member_preview(row, current.settings, member_edit.result.settings, member_preview)
            members.append(PreparedProfileMember(row, member_edit, member_role, result))
        if members:
            binding = [(item.result, _preview_key(item.edit.key),
                        item.edit.owner._replace(key=_preview_key(item.edit.owner.key)))
                       for item in members]
            preview["preview_id"] = sha256(json.dumps((preview["preview_id"], binding), sort_keys=True).encode()).hexdigest()
        else:
            preview["members"] = []
            preview["eligible"] = pilot_role and not pilot_workers
            preview["reason"] = "" if preview["eligible"] else "no eligible test worker"
        if pilot_role and members:
            preview["eligible"] = all(item.result["eligible"] for item in members)
            preview["reason"] = next((item.result["reason"] for item in members if not item.result["eligible"]), "")
    if members:
        token = preview["preview_id"]
        prefix = token.rpartition(":")[0] + ":" if remove_override else ""
        owners = [(item.row.id, item.row.current_session, item.row.ownership.generation
                   if isinstance(item.row.ownership, staff.RecordedOwnership) else 0) for item in members]
        binding = json.dumps((token, owners), sort_keys=True)
        preview["preview_id"] = prefix + sha256(binding.encode()).hexdigest()
        preview["members"] = [item.result for item in members]
    return PreparedProfileMove(preview, role, profile_role, ad_hoc_role, target, configuration, record, edit,
                               already_removed, tuple(members), pilot)


def preview_move(scope: ProfileMoveScope, target: ProfileMoveTarget, request_id: str, *, pilot: bool = False,
                 scheduled: bool = False) -> ModelPreview:
    """Read and bind the profile and account without changing saved state."""
    if not target.model and target.account and not target.remove_override:
        return _preview_account_move(scope, target, request_id, scheduled=scheduled)
    target = _with_default_effort(target)
    _validate_profile_target(scope, target)
    if pilot and _is_live_role(scope):
        return _prepare_role_move(scope, target, request_id, scheduled=scheduled).preview
    return _prepare_profile_move(scope, target, request_id, pilot=pilot, scheduled=scheduled).preview


def _is_live_role(scope: ProfileMoveScope) -> bool:
    """The installed registry holds the defaults of the live sessions. The pilot registry holds the test defaults."""
    return (not scope.member and not _profile_role(scope.role)[1]
            and not moves.is_profile_pilot_registry(models_registry.registry_path()))


@dataclass(frozen=True)
class PreparedRoleMove:
    """A role default and the sessions that restart with it."""

    preview: ModelPreview
    role: Role
    settings: models_registry.LaunchSettings
    configuration: models_registry.RegistryEditBase
    record: staff.StaffSnapshot
    current_account: str

    @property
    def group(self) -> role_map.ClaudeGroup:
        return _role_group(self.role)


def _role_group(role: Role) -> role_map.ClaudeGroup:
    return "units" if role.kind == "unit" else "producers" if role.kind == "producer" else "showrunners"


def _live_role_rows(record: staff.StaffSnapshot, role: Role, configuration: models_registry.RegistryEditBase, *,
                    own_settings: bool = False) -> list[staff.StaffRow]:
    """Select the live sessions that use the role default, or the live sessions that have their own settings."""
    kind = next(iter(role.worker_roles), role.kind)
    rows = [row for row in role_rows(record, role)
            if moves.is_profile_member(row, kind) and not isinstance(row.paused, staff.Paused)
            and _has_named_profile(row, record, configuration) == own_settings]
    if role.kind == "worker":
        return rows
    observed = _observe(rows)
    return [row for row in rows if isinstance(live := observed[row.id], unit_lookup.LabeledSession)
            or live.state is SessionState.NO_PANE]


def _role_member_preview(row: staff.StaffRow, preview: ModelPreview, record: staff.StaffSnapshot,
                         configuration: models_registry.RegistryEditBase, *, inherits: bool) -> ProfileMemberResult:
    owner = models_registry.resolve_profile_owner(base_kind(row.kind), row.id, record)
    actual = _member_settings(row, owner, configuration)
    account = preview["account"]
    if row.kind != "worker" and account == preview.get("actual_account"):
        # The role account does not change, so a session with its own account stays on it.
        group = role_map.member_account_role(moves.member_group(row), "codex" if account.startswith("codex") else "claude")
        pin = moves.member_pin(row.id, group, test_member=False)
        account = account if isinstance(pin, moves.FollowMemberGroup) else pin.label
    return ProfileMemberResult(
        member=row.name, owner=row.id, account=account, actual_profile=_profile_values(actual),
        actual_account=_profile_member_account(row, actual.kind),
        profile=preview["profile"] if inherits else _profile_values(actual), eligible=preview["eligible"],
        reason=preview["reason"], revision=preview["revision"], operation_id="", status="preview")


def _role_preview_id(role: Role, target: ProfileMoveTarget, request_id: str) -> str:
    """Bind only the selection of the user. The sessions of the role can change before Save."""
    binding = json.dumps((role.kind, target.model, target.effort, target.account, request_id))
    return sha256(binding.encode()).hexdigest()


def _prepare_role_move(scope: ProfileMoveScope, target: ProfileMoveTarget, request_id: str, *,
                       scheduled: bool = False) -> PreparedRoleMove:
    """Name each live session that restarts when the role default changes."""
    from scripts.agents import worker_switch

    role, _ = _profile_role(scope.role)
    configuration = models_registry.preview_snapshot({**os.environ, models_registry.OPERATION_ENVIRONMENT[1]: ""})
    settings = models_registry.requested_model(target.model, target.effort, configuration)
    owners, _ = _default_edit(role, target.model, settings, configuration)
    owner = owners[0]
    actual = models_registry.resolve_owned_profile(owner, configuration).settings
    record = staff.initial_snapshot()
    account, current, reason = target.account, "", ""
    try:
        role_accounts = accounts.read_authoritative_role_map()
        try:
            current = accounts.profile_preview_account(role_accounts, settings.kind, _role_group(role),
                                                       claude_worker=role.kind == "worker").label
        except accounts.AccountsError:
            if not account:
                raise
        account = account or current
        if scheduled:
            _ = accounts.scheduled_profile_destination(account, settings.kind)
        elif account != current:
            _ = _pilot_profile_account(account, settings, configuration)
    except accounts.AccountsError as error:
        reason = str(error)
    preview = ModelPreview(
        role=next(iter(role.worker_roles), role.kind), key=_preview_key(owner.key), source=_preview_key(owner.key),
        account=account, requested_account=target.account, account_verified=not reason, eligible=not reason, reason=reason,
        actual_profile=_profile_values(actual), profile=_profile_values(settings), revision=configuration.revision,
        request_id=request_id, preview_id=_role_preview_id(role, target, request_id), actual_account=current)
    rows, left_out = _without_locked_rows(_live_role_rows(record, role, configuration), settings.kind)
    if left_out:
        preview["left_out"] = left_out
    inherits = frozenset(row.id for row in rows)
    if role.kind == "worker":
        # A new account moves all workers. The same account restarts only the workers of this role.
        # A worker of this role changes its program now only if it has an open task.
        other = [row for row in rows if models_registry.member_family(row) not in ("assigned", settings.kind)]
        switched = worker_switch.with_open_task(other, record) if account else []
        restarted = (accounts.workers_to_restart(record, account, inherits, same_account=account == current)
                     if account else ())
        rows = [*(row for row in restarted if (account != current or row.id in inherits) and row not in switched), *switched]
    preview["members"] = [_role_member_preview(row, preview, record, configuration, inherits=row.id in inherits)
                          for row in rows]
    return PreparedRoleMove(preview, role, settings, configuration, record, current)


class RoleMoveProgress(TypedDict):
    default_saved: bool
    account_selected: bool
    # These sessions started again, and their native settings are not proved yet.
    restarted: list[str]
    # `agents resume` reads the old setting of each program change here.
    rollback_rows: dict[str, ProfileRowRollback]
    members: list[ProfileMemberResult]


def _role_submissions(role: Role) -> list[moves.ProfileSubmission]:
    registry = str(models_registry.registry_path().absolute())
    records: list[moves.ProfileSubmission] = []
    for saved in moves.profile_submissions():
        if saved.registry != registry:
            continue
        try:
            scope, _ = saved.request_target()
            if not scope.member and _profile_role(scope.role)[0] == role:
                records.append(saved)
        except ValueError as error:
            print(f"Cannot read role move {saved.request_id}: {error}", file=sys.stderr)
    return records


def _open_role_move(prepared: PreparedRoleMove, target: ProfileMoveTarget,
                    records: list[moves.ProfileSubmission]) -> moves.ProfileSubmission | None:
    """Only the newest move of this role can continue."""
    preview = prepared.preview
    if not records or preview["actual_profile"] != preview["profile"]:
        return None
    saved = records[-1]
    if saved.result or not saved.progress or saved.request_target()[1] != target:
        return None
    progress = cast(RoleMoveProgress, json.loads(saved.progress))
    account = cast(ModelPreview, json.loads(saved.preview))["account"]
    role_account = prepared.role.kind == "worker" or prepared.settings.kind == "claude"
    replaced = role_account and progress["account_selected"] and prepared.current_account != account
    return None if replaced else saved


def _end_older_role_moves(records: list[moves.ProfileSubmission]) -> None:
    for saved in records:
        try:
            if saved.result or moves.profile_submission_is_running(saved):
                continue
            progress = cast(RoleMoveProgress, json.loads(saved.progress or "{}"))
            ended = {member["owner"]: member for member in progress.get("members", [])}
            if progress.get("rollback_rows", {}).keys() - ended.keys():
                # Resume needs the old setting until the program change ends.
                continue
            with moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview) as old:
                if old.result:
                    continue
                if old.progress != saved.progress:
                    raise ValueError("The move changed before the claim.")
                preview = cast(ModelPreview, json.loads(old.preview))
                for member in preview.get("members", []):
                    if member["owner"] not in ended:
                        member.update(status="scheduled", reason="", operation_id=old.operation_id)
                        ended[member["owner"]] = member
                _ = _role_report(old, preview, ended, progress)
        except (OSError, ValueError) as error:
            print(f"Cannot end role move {saved.request_id}: {error}", file=sys.stderr)


def _apply_role_move(preview_id: str, request_id: str, scope: ProfileMoveScope, target: ProfileMoveTarget, *,
                     digest: bool, family: str, admission: AbstractContextManager[None] | None) -> ProfileMoveResult:
    """Save the role default one time, then restart each live session that uses it at this time.

    A new request for a Move that is still open continues that Move.
    """
    inputs = profile_submission_inputs(scope, target)
    saved = moves.read_profile_submission(request_id, inputs, preview_id, digest=digest)
    if saved is not None and saved.result:
        result = cast(ModelPreview, json.loads(saved.result))
        return ProfileMoveResult(result, result.get("exit_code", 0))
    requested, target = target, _with_default_effort(target)
    _validate_profile_target(scope, target)
    prepared = _prepare_role_move(scope, target, request_id)
    if family and prepared.preview["profile"]["family"] != family:
        raise ValueError("The selected model belongs to a different family.")
    older: list[moves.ProfileSubmission] = []
    if saved is None:
        prepared_id = prepared.preview["preview_id"]
        if (moves.profile_preview_digest(prepared_id) if digest else prepared_id) != preview_id:
            raise moves.StaleProfilePreview()
        if not prepared.preview["eligible"]:
            raise ValueError(prepared.preview["reason"])
        older = _role_submissions(prepared.role)
        started = _open_role_move(prepared, requested, older)
        if started is not None:
            saved, digest = started, False
            request_id, inputs, preview_id = saved.request_id, saved.inputs, saved.preview_id
    if saved is not None:
        prepared = replace(prepared, preview=cast(ModelPreview, json.loads(saved.preview)))
    preview = prepared.preview
    with moves.claim_profile_submission(request_id, inputs, preview_id, json.dumps(preview, sort_keys=True),
                                        digest=digest, admission=admission) as submission:
        if submission.result:
            result = cast(ModelPreview, json.loads(submission.result))
            return ProfileMoveResult(result, result.get("exit_code", 0))
        progress = (cast(RoleMoveProgress, json.loads(submission.progress)) if submission.progress
                    else RoleMoveProgress(default_saved=False, account_selected=False, restarted=[], rollback_rows={}, members=[]))
        ended = {member["owner"]: member for member in progress["members"]}
        waiting = [member for member in preview.get("members", []) if member["owner"] not in ended]
        if not progress["default_saved"]:
            _save_role_default(prepared, target)
            _end_older_role_moves(older)
            progress["default_saved"] = True
            progress["rollback_rows"] = _role_rollback_rows(prepared, waiting)
            submission = moves.record_profile_submission_progress(submission, json.dumps(progress))
        if not progress["account_selected"]:
            _select_account_of_role(prepared)
            progress["account_selected"] = True
            submission = moves.record_profile_submission_progress(submission, json.dumps(progress))
        outcomes = _restart_role_members(prepared, waiting, submission.operation_id, progress, resumed=saved is not None)
        progress["members"].extend(member for member in outcomes if member["status"] != "pending")
        ended.update((member["owner"], member) for member in outcomes)
        return _role_report(submission, preview, ended, progress)


def _role_report(submission: moves.ProfileSubmission, preview: ModelPreview,
                 ended: dict[str, ProfileMemberResult], progress: RoleMoveProgress) -> ProfileMoveResult:
    report = preview.copy()
    report["operation_id"] = submission.operation_id
    report["members"] = [ended[member["owner"]] for member in preview.get("members", [])]
    statuses = {member["status"] for member in report["members"]}
    report["status"] = next((status for status in ("pending", "rolled back", "confirmed") if status in statuses),
                            "scheduled")
    report["reason"] = "; ".join(f"{member['member']}: {member['reason']}" for member in report["members"]
                                 if member["status"] == report["status"] and member["reason"])
    code = int(bool(statuses & {"pending", "rolled back"}))
    report["exit_code"] = code
    if "pending" in statuses:
        _ = moves.record_profile_submission_progress(submission, json.dumps(progress))
    else:
        moves.finish_profile_submission(submission, json.dumps(report, sort_keys=True))
    return ProfileMoveResult(report, code)


def _save_role_default(prepared: PreparedRoleMove, target: ProfileMoveTarget) -> None:
    configuration = models_registry.preview_snapshot({**os.environ, models_registry.OPERATION_ENVIRONMENT[1]: ""})
    owners, changes = _default_edit(prepared.role, target.model, prepared.settings, configuration)
    edit = models_registry.prepare_group_profile_edit(owners, configuration, changes, role=prepared.role.kind)
    saved = models_registry.apply_group_profile_edit(edit)
    if saved.publication is models_registry.RegistryPublication.UNCONFIRMED:
        raise ValueError(saved.detail)


def _role_rollback_rows(prepared: PreparedRoleMove, waiting: list[ProfileMemberResult]) -> dict[str, ProfileRowRollback]:
    """Keep the old setting of each session that changes its program as a possible own setting."""
    rows: dict[str, ProfileRowRollback] = {}
    for member in waiting:
        row = prepared.record.by_id(staff.StaffId(member["owner"]))
        if row is None or not _profile_family_changes(member):
            continue
        before = settings_from_profile(member["actual_profile"])
        owner = models_registry.resolve_profile_owner(base_kind(row.kind), row.id, prepared.record)
        old = models_registry.prepare_profile_edit(base_kind(row.kind), owner, "", prepared.configuration,
            models_registry.role_profile(before.kind, before.model, before.effort)).rows.changes[-1]
        rows[row.id] = ProfileRowRollback(key=old.key, previous=old.replacement, published="")
    return rows


def _role_change_reason(role: Role) -> str:
    return f"the default of the {role.kind} role changed"


def _select_account_of_role(prepared: PreparedRoleMove) -> None:
    account, family, why = prepared.preview["account"], prepared.settings.kind, _role_change_reason(prepared.role)
    if prepared.role.kind == "worker":
        # Claude workers can use the account of the showrunners now. Save gives them their own account.
        if family == "claude" or account != prepared.current_account:
            # A retry can see the new route before the authority clears the pins.
            _select_workers_account(family, account, why, changed=account != prepared.preview.get("actual_account"))
    elif family == "claude" and account != prepared.preview.get("actual_account"):
        _select_role_account(prepared, account, why)


def _restart_is_open(row: staff.StaffRow, operation: str) -> bool:
    """The worker started again, and its last step waits for the same operation."""
    claim = moves.read_member_move_claims(row.id).admitted
    return isinstance(claim, moves.MemberMoveClaim) and claim.request.operation == operation


def _restart_role_members(prepared: PreparedRoleMove, waiting: list[ProfileMemberResult], operation: str,
                          progress: RoleMoveProgress, *, resumed: bool) -> list[ProfileMemberResult]:
    """Restart the sessions of the role. Each session reads the saved role default."""
    account, why = prepared.preview["account"], _role_change_reason(prepared.role)
    results: dict[str, ProfileMemberResult] = {}
    rows: dict[staff.StaffId, staff.StaffRow] = {}
    switched: list[staff.StaffRow] = []
    restarts: dict[staff.StaffId, str] = {}
    for member in waiting:
        result = member.copy()
        result["operation_id"] = operation
        results[member["owner"]] = result
        row = prepared.record.by_id(staff.StaffId(member["owner"]))
        if row is None:
            result["status"], result["reason"] = "scheduled", ""
        elif row.id in progress["rollback_rows"]:
            switched.append(row)
        else:
            restart = sha256(f"{operation}:{row.id}".encode()).hexdigest()[:32]
            confirms = row.kind == "worker" and _restart_is_open(row, restart)
            if resumed and not confirms:
                if _prove_role_member(row, result):
                    continue
                if row.id in progress["restarted"]:
                    if _has_named_profile(row, prepared.record, prepared.configuration):
                        # The session got its own setting after its restart. The role default is not its setting now.
                        result["status"], result["reason"] = "scheduled", ""
                    continue
            rows[row.id] = row
            restarts[row.id] = restart
    outcomes: dict[staff.StaffId, accounts.SessionMoveOutcome] = {}
    if prepared.role.kind == "worker":
        # A worker of another role, or with its own setting, moves to the account and keeps its settings.
        inherits = {row.id for row in _live_role_rows(prepared.record, prepared.role, prepared.configuration)}
        restarts = {row: restart if row in inherits else "" for row, restart in restarts.items()}
        outcomes = accounts.restart_workers(restarts, account, why=why) if restarts else {}
    else:
        for selected in sorted({results[row]["account"] for row in rows}):
            members = tuple(row for row in rows.values() if results[row.id]["account"] == selected)
            outcomes.update(zip((row.id for row in members), accounts.move_sessions(
                tuple(row.id for row in members), selected, why=why, staff_members=members, user_command=True,
                check_target=False, restart=True), strict=True))
    for row in rows.values():
        if not _record_restart(row, results[row.id], outcomes.get(row.id)) and row.id not in progress["restarted"]:
            progress["restarted"].append(row.id)

    def switch(row: staff.StaffRow) -> ProfileMemberResult:
        return _switch_role_member(prepared, row, results[row.id], operation, progress["rollback_rows"][row.id])

    if prepared.role.kind == "worker":
        results.update((member["owner"], member) for member in accounts.move_in_parallel(
            switched, partial(_switch_role_worker, switch, results, operation)))
    else:
        results.update((row.id, switch(row)) for row in switched)
    return list(results.values())


def _switch_role_worker(switch: Callable[[staff.StaffRow], ProfileMemberResult], results: Mapping[str, ProfileMemberResult],
                        operation: str, row: staff.StaffRow) -> ProfileMemberResult:
    """Change the program of one worker, unless its task ended before the change started."""
    from scripts.accounts import pane_moves
    from scripts.agents import stop_resume

    result = results[row.id]
    try:
        if (pane_moves.program_changes_at_next_task(row, staff.authority_snapshot())
                and not stop_resume.profile_switch_is_terminal(row, operation)):
            result["status"], result["reason"] = "scheduled", ""
            return result
        return switch(row)
    except (OSError, ValueError, staff.StaffRefused) as error:
        return _profile_switch_outcome(result, stop_resume.ProfileSwitchPending(str(error)))


def _select_workers_account(family: staff.NativeFamily, account: str, why: str, *, changed: bool) -> None:
    if family == "codex":
        _ = accounts.swap("workers", account, why=why, user_command=True, worker_moves="none")
    else:
        accounts.select_claude_workers_account(account, why, clear_pins=changed)


def _select_role_account(prepared: PreparedRoleMove, account: str, why: str) -> None:
    """Select the group account. A session with its own setting stays on its account."""
    group = prepared.group
    own = _live_role_rows(prepared.record, prepared.role, prepared.configuration, own_settings=True)
    _ = accounts.set_group_account(group, account, why=why, reuse_current=True,
                                   hand_wait=moves.HandMoveWait(group, account, moves.MoveInitiator.HAND))
    for row in own:
        current = _profile_member_account(row, "claude") if models_registry.member_family(row) == "claude" else ""
        if current and current != account:
            # The group watcher leaves a pinned session on its account.
            _ = moves.pin_member(row.id, group, current, test_member=False)


def _local_member(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    machine = staff.member_machine(row)
    if not machine and base_kind(row.kind) == "worker":
        parent = record.parent_of(row)
        if parent is not None:
            machine = staff.member_machine(parent)
    return bool(machine) and staff.same_worktree_host(machine, remote.local_machine())


def _prove_worker_pass(row: staff.StaffRow, record: staff.StaffSnapshot, result: ProfileMemberResult) -> bool:
    from scripts.accounts import pane_moves
    from scripts.direct import progress_history, recorder_state
    from scripts.herdr import worker_panes

    try:
        run = pane_moves.run_for_worker(row, record)
        passed = worker_panes.worker_pass(row, run, record=record) if run != Path() else {}
        if passed.get("status") not in ("active", "refused"):
            result["status"], result["reason"] = "scheduled", ""
            return True
        launch = progress_history.parked_worker_launch(passed)
        if isinstance(launch, progress_history.ParkedLaunchUnavailable):
            result["status"], result["reason"] = "pending", launch.value
            return False
        account = _profile_member_account(row, launch.family)
    except (OSError, ValueError, recorder_state.OldRecorderState) as error:
        result["status"], result["reason"] = "pending", f"Cannot read the worker pass: {error}"
        return False
    profile = result["profile"]
    for field, actual, expected in (("conversation", launch.thread, row.current_session),
                                    ("family", launch.family, profile["family"]), ("model", launch.model, profile["model"]),
                                    ("effort", launch.effort, profile["effort"]), ("account", account, result["account"])):
        if actual != expected:
            result["status"], result["reason"] = "pending", f"The worker {field} is {actual!r}. Expected {expected!r}."
            return False
    result.update(status="confirmed", reason="", observed_account=account,
                  observed_profile=PreviewProfile(family=launch.family, model=launch.model, effort=launch.effort))
    return True


def _prove_role_member(row: staff.StaffRow, result: ProfileMemberResult) -> bool:
    """Record the native settings of a restarted session."""
    proof = _profile_account_proof(row, settings_from_profile(result["profile"]))
    if proof.state is SessionState.ABSENT and row.kind == "worker":
        record = staff.initial_snapshot()
        current = record.by_id(row.id) or row
        if _local_member(current, record):
            return _prove_worker_pass(current, record, result)
    if proof.state is SessionState.CONFIRMED and proof.account == result["account"]:
        result["status"], result["reason"] = "confirmed", ""
        result["observed_profile"], result["observed_account"] = result["profile"], proof.account
        return True
    result["status"], result["reason"] = "pending", proof.reason or "the native account is unconfirmed"
    return False


def _record_restart(row: staff.StaffRow, result: ProfileMemberResult, outcome: accounts.SessionMoveOutcome | None) -> bool:
    """Record the result of a restart. False means that the session started and its settings are not proved yet."""
    from scripts.agents import stop_results

    if isinstance(outcome, stop_results.ClaudeUp):
        return _prove_role_member(row, result)
    if outcome is None or isinstance(outcome, (accounts.SessionIdlePaneClosed, stop_results.WorkerKeptStopped)) or (
            isinstance(outcome, accounts.SessionMoveRefused) and outcome.returncode == 0):
        # The session has no work now. Its next start uses the role default.
        result["status"], result["reason"] = "scheduled", ""
    elif isinstance(outcome, accounts.SessionMoveRefused):
        unconfirmed = outcome.reason in tuple(accounts.UnconfirmedMove)
        result["status"], result["reason"] = "pending" if unconfirmed else "rolled back", outcome.reason
    else:
        result["status"] = "pending"
        result["reason"] = accounts.move_result_line(outcome).removeprefix(f"{outcome.session_id}: ")
        result["short_reason"] = accounts.move_result_short_reason(outcome)
    return True


def _switch_role_member(prepared: PreparedRoleMove, row: staff.StaffRow, result: ProfileMemberResult,
                        operation: str, old: ProfileRowRollback) -> ProfileMemberResult:
    """Change the program of one session. A failed change keeps the old setting as its own setting."""
    from scripts.agents import stop_resume

    before, settings = settings_from_profile(result["actual_profile"]), prepared.settings
    account = result["account"]
    # A producer does not change the Codex account of the workers, so another Codex account belongs to this session only.
    own_account = row.kind != "worker" and settings.kind == "codex" and account != prepared.current_account
    selected = ProfileMoveTarget(account=account if own_account else "")

    def verify_profile() -> None:
        member = models_registry.resolve_profile_owner(base_kind(row.kind), row.id, staff.authority_snapshot())
        current = models_registry.resolve_owned_profile(member, models_registry.current_launch_snapshot(),
                                                        requested_family=settings.kind)
        if _profile_values(current.settings) != result["profile"]:
            raise ValueError("the destination profile changed before the stop")

    return _profile_switch_outcome(result, stop_resume.switch_profile(
        row, prepared.record, settings, account, operation, result["revision"], before,
        publish_profile=lambda: None, verify_profile=verify_profile,
        restore_profile=partial(stop_resume.replace_model_row, old["key"], old["published"], old["previous"]),
        pin_account=_switch_pins_account(row, selected, settings.kind, account)))


def _account_member_state(row: staff.StaffRow, record: staff.StaffSnapshot,
                          configuration: models_registry.LaunchModelConfiguration,
                          observation: unit_lookup.LabeledSession | SessionResult
                          ) -> tuple[models_registry.LaunchSettings, str]:
    from scripts.agents import member_launch, restart
    from scripts.herdr import worker_panes

    requested = models_registry.member_family(row)
    if is_test_kind(row.kind):
        settings = member_launch.staff_launch_settings(row, record, configuration)
    else:
        owner = models_registry.resolve_profile_owner(base_kind(row.kind), row.id, record)
        settings = _member_settings(row, owner, configuration)
    family = settings.kind if requested == "assigned" else requested
    home = row.home
    if isinstance(observation, unit_lookup.LabeledSession):
        client = herdr.Herdr(observation.place.session)
        native = client.foreground_launch(observation.place.pane, family)
        if native.process.current_identity != row.current_session:
            raise ValueError(f"{row.name}: the native owner changed during preview")
        variable = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
        home = staff.SessionHome(process_account_home(native.process.environment, variable, family))
        profile = _account_pane_profile(client, observation.place.pane, row.current_session, family, home.path)
        settings = settings_from_profile(profile, settings.service_tier)
    else:
        try:
            saved_family, environment, arguments = restart.session_launch(row.current_session, row.name)
        except OSError:
            pass
        else:
            if saved_family == settings.kind:
                settings = worker_panes.kept_settings(settings, arguments)
                variable = "CODEX_HOME" if saved_family == "codex" else "CLAUDE_CONFIG_DIR"
                # The homes share one transcript folder, so a launch from a transcript can name a different home.
                if not isinstance(home, staff.SessionHome) and (value := environment.get(variable)):
                    home = staff.SessionHome(Path(value))
    if not isinstance(home, staff.SessionHome):
        return settings, ""
    label = accounts.codex_home_label(home.path) if settings.kind == "codex" else accounts.claude_config_label(home.path)
    return settings, label


def _account_pane_profile(client: herdr.Herdr, pane: str, identity: str, family: staff.NativeFamily,
                          home: Path) -> PreviewProfile:
    terminal = client.command_terminal(pane)
    if family == "codex":
        footer = client.command_footer(pane, terminal, target=identity, codex=True)
        profiles = accounts.codex_pane_models(client, pane, terminal, identity, home, footer)
        if len(profiles) != 1:
            raise ValueError(f"{pane}: the Codex profile is unproved")
        visible, = profiles
    else:
        visible = claude_pane_profile(client, pane, terminal, identity)
        if not visible.model:
            raise ValueError(f"{pane}: the Claude profile is unproved")
    return PreviewProfile(family=family, model=visible.model, effort=visible.effort)


def _preview_account_move(scope: ProfileMoveScope, target: ProfileMoveTarget, request_id: str, *,
                          scheduled: bool = False) -> ModelPreview:
    if target.effort:
        raise ValueError("an account move accepts no effort")
    role, ad_hoc = _profile_role(scope.role)
    if ad_hoc:
        raise ValueError("an account move requires a continuing role")
    record = staff.initial_snapshot()
    if scope.member:
        member = _named_member(scope.member, record)
        if not isinstance(member, staff.StaffRow) or not moves.is_profile_member(member, next(iter(role.worker_roles), role.kind)):
            raise ValueError("Select a current member of this role.")
        test_scope = is_test_kind(member.kind)
        if scheduled and not test_scope:
            raise ValueError("Only test members can schedule a move.")
        rows = [member]
    else:
        test_scope = True
        rows = [row for row in _test_role_rows(record, role) if moves.is_profile_member(row, role.kind)]
    configuration = models_registry.preview_snapshot()
    launch_configuration = models_registry.LaunchModelConfiguration(*configuration)
    observations = _observe(rows)
    family: staff.NativeFamily = "codex" if target.account.startswith("codex") else "claude"
    account = ""
    reason = ""
    try:
        routes = accounts.read_authoritative_role_map()
        if test_scope:
            selected = accounts.profile_preview_account(routes, family, "units", requested=target.account, test_role=True).label
            _ = accounts.check_profile_switch_account(family, selected)
        else:
            selected = target.account
            _check_worker_account(role, routes, family, selected)
        account = selected
    except (accounts.AccountsError, ValueError) as error:
        reason = str(error)
    members: list[ProfileMemberResult] = []
    for row in rows:
        if (not scope.member and isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.family != family):
            continue
        settings, source = _account_member_state(row, record, launch_configuration, observations[row.id])
        if not scope.member and settings.kind != family:
            continue
        refusal = reason or (f"{row.name} uses {settings.kind}" if settings.kind != family else "")
        if not refusal and not test_scope:
            try:
                _ = _pilot_profile_account(account, settings, configuration)
            except accounts.AccountsError as error:
                refusal = str(error)
        profile = _profile_values(settings)
        members.append(ProfileMemberResult(member=row.name, owner=row.id, account=account, actual_account=source,
            actual_profile=profile, profile=profile, eligible=not refusal, reason=refusal, revision=configuration.revision,
            native_session=row.current_session, owner_generation=row.ownership.generation
            if isinstance(row.ownership, staff.RecordedOwnership) else 0, operation_id="", status="preview"))
    reason = reason or ("no eligible test member" if not members else next((item["reason"] for item in members if not item["eligible"]), ""))
    revision = sha256(json.dumps((scope.role, scope.member, target.account, configuration.revision, members, reason),
                                 sort_keys=True).encode()).hexdigest()
    token = sha256(f"{revision}:{request_id}".encode()).hexdigest()
    profile = members[0]["profile"] if len(members) == 1 else PreviewProfile(family=family, model="", effort="")
    preview = ModelPreview(role=scope.role, key=scope.member, source=scope.role, account=account,
                           requested_account=target.account, account_verified=not reason, eligible=not reason,
                           reason=reason, actual_profile=profile, profile=profile, revision=revision,
                           request_id=request_id, preview_id=token, members=members)
    if len(members) == 1:
        preview["owner"] = members[0]["owner"]
        preview["actual_account"] = members[0].get("actual_account", "")
    return preview


class AppliedAccountMove(TypedDict):
    applied_pane: str
    applied_native: str


def _recorded_account_move(row: staff.StaffRow, operation: str, account: str) -> bool:
    if base_kind(row.kind) == "worker":
        entries = [entry for entry in moves.read_moves() if entry["move_id"] == operation and entry["subject"] == row.id]
        return (any(entry["kind"] == "requested" and entry["to"] == account for entry in entries)
                and any(entry["kind"] == "confirmed" for entry in entries))
    try:
        progress = moves.read_tracked_move(operation).progress
    except FileNotFoundError:
        return False
    return any(item.member.reference == row.id and isinstance(item.state, (moves.MemberMoved, moves.MemberAlreadyOnTarget))
               and item.state.target == account for item in progress.members)


def _account_move_pending(row: staff.StaffRow, operation: str) -> bool:
    claim = moves.read_member_move_claims(row.id).admitted
    saved = moves.read_latest_request(row.current_session)
    return ((isinstance(claim, moves.MemberMoveClaim) and claim.request.operation == operation)
            or (isinstance(saved, moves.LatestMoveRequest) and saved.request_id == operation))


def _account_process_home(client: herdr.Herdr, pane: str, identity: str, family: staff.NativeFamily) -> Path:
    native = client.native_pane_process(pane, family, pane_reader.PROGRAM_TIMEOUT_SECONDS)
    if native.current_identity != identity:
        raise ValueError("the destination native owner is unproved")
    variable = "CODEX_HOME" if family == "codex" else "CLAUDE_CONFIG_DIR"
    return process_account_home(native.environment, variable, family)


def _profile_member_account(row: staff.StaffRow, family: staff.NativeFamily) -> str:
    home = row.home
    if not isinstance(home, staff.SessionHome):
        return ""
    return accounts.codex_home_label(home.path) if family == "codex" else accounts.claude_config_label(home.path)


def _prove_profile_pane(row: staff.StaffRow, owner: unit_lookup.LabeledSession | SessionResult,
                        settings: models_registry.LaunchSettings) -> SessionResult:
    if isinstance(owner, SessionResult):
        return owner
    client = herdr.Herdr(owner.place.session)
    pane = owner.place.pane
    try:
        verify_live_pane_profile(client, pane, row.current_session, settings)
        home = _account_process_home(client, pane, row.current_session, settings.kind)
        account = accounts.codex_home_label(home) if settings.kind == "codex" else accounts.claude_config_label(home)
    except (OSError, ValueError, HerdrFailure, subprocess.SubprocessError) as error:
        return SessionResult(SessionState.FAILED, str(error))
    return SessionResult(SessionState.CONFIRMED, account=account)


def _profile_account_proof(row: staff.StaffRow, settings: models_registry.LaunchSettings) -> SessionResult:
    record = staff.initial_snapshot()
    current = record.by_id(row.id) or row
    local = _observe([current])[current.id]
    if isinstance(local, unit_lookup.LabeledSession):
        return _prove_profile_pane(current, local, settings)
    if _local_member(current, record):
        return local
    peer = _peer_results([current], ["prove-profile", settings.kind, settings.model, settings.effort],
                         (SessionState.CONFIRMED, SessionState.FAILED, SessionState.UNKNOWN,
                          SessionState.ABSENT, SessionState.NO_PANE, SessionState.MOVING))[current.id]
    return local if peer.state is SessionState.ABSENT and local.state is not SessionState.ABSENT else peer


def _move_peer_account(row: staff.StaffRow, record: staff.StaffSnapshot, owner: unit_lookup.LabeledSession,
                       settings: models_registry.LaunchSettings, destination: str, operation: str,
                       source: str) -> SessionResult:
    from scripts.agents import stop_results

    proof = _prove_profile_pane(row, owner, settings)
    if (proof.state is SessionState.CONFIRMED and proof.account == destination
            or _recorded_account_move(row, operation, destination)):
        return proof
    if not is_test_kind(row.kind):
        _ = _pilot_profile_account(destination, settings, models_registry.preview_snapshot())
    outcome = accounts.move_profile_account(row, record, destination, operation, source)
    if not isinstance(outcome, stop_results.ClaudeUp):
        return SessionResult(SessionState.FAILED, accounts.move_result_line(outcome),
                             short_reason=accounts.move_result_short_reason(outcome))
    current = staff.initial_snapshot().by_id(row.id) or row
    return _prove_profile_pane(current, _observe([current])[current.id], settings)


def _idle_worker_settings(row: staff.StaffRow, record: staff.StaffSnapshot, target: ProfileMoveTarget,
                          member: ProfileMemberResult) -> bool:
    from scripts.agents import member_launch

    profile_change = bool(target.model) or target.remove_override
    if not isinstance(row.role, staff.KnownWorkerRole) or (not profile_change and member.get("native_session") != row.current_session):
        return False
    configuration = models_registry.current_launch_snapshot()
    owner = models_registry.resolve_profile_owner("worker", row.id, record)
    profile = models_registry.resolve_owned_profile(owner, configuration)
    if profile_change and ((profile.key == owner.key) == target.remove_override
            or _profile_values(profile.settings) != member["profile"]):
        return False
    launch = member_launch.worker_launch(row.role.value, profile.settings.kind, member=row, configuration=configuration)
    if not profile_change or target.account and target.account != member.get("actual_account"):
        return launch.account.label == target.account
    if not _profile_family_changes(member):
        member["account"] = launch.account.label
    return launch.account.label == member["account"]


def recover_idle_worker_saves(member_id: str = "", failed_request: str = "") -> None:
    from scripts.accounts import pane_moves
    from scripts.herdr import worker_panes

    registry = str(models_registry.registry_path().absolute())
    seen: set[str] = set()
    for saved in reversed(tuple(moves.profile_submissions())):
        if saved.registry != registry or (failed_request and saved.request_id != failed_request):
            continue
        try:
            scope, target = saved.request_target()
            if scope.role != "worker" or not scope.member or (member_id and scope.member != member_id):
                continue
            report = cast(ModelPreview, json.loads(saved.preview))
            match report:
                case {"members": [{"owner": str(owner)} as member]} if owner == scope.member:
                    pass
                case _:
                    continue
            older = scope.member in seen
            seen.add(scope.member)
            if saved.result or moves.profile_submission_is_running(saved):
                continue
            identity = staff.StaffId(scope.member)
            with worker_panes.worker_id_lock(identity):
                record = staff.initial_snapshot()
                row = record.by_id(identity)
                if (row is None or not moves.is_profile_member(row, "worker") or staff.must_stay_stopped(row)
                        or not pane_moves.program_changes_at_next_task(row, record)):
                    continue
                matches = False
                parent = record.parent_of(row)
                if not older and not failed_request and parent and _local_member(row, record):
                    try:
                        if isinstance(worker_panes.observe_worker(parent.id, row, record), worker_panes.ClosedWorker):
                            matches = _idle_worker_settings(row, record, target, member)
                    except (OSError, ValueError, RuntimeError, staff.StaffRefused, subprocess.SubprocessError) as error:
                        print(f"Cannot confirm the settings of {row.id}: {error}", file=sys.stderr)
                status, reason = "scheduled", ""
                if not matches:
                    status, reason = "rolled back", "The save did not finish. Select Move and save again."
                    member["short_reason"] = reason
                member.update(operation_id=saved.operation_id, status=status, reason=reason)
                report.update(operation_id=saved.operation_id, status=status, reason=reason,
                              account=member["account"], exit_code=int(not matches))
                moves.finish_profile_submission(saved, json.dumps(report, sort_keys=True), interrupted=True)
        except BlockingIOError:
            continue
        except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError,
                staff.StaffRefused, subprocess.SubprocessError) as error:
            print(f"Cannot end worker move {saved.request_id}: {error}", file=sys.stderr)


def _apply_account_move(preview_id: str, request_id: str, scope: ProfileMoveScope,
                        target: ProfileMoveTarget, inputs: str, saved: moves.ProfileSubmission | None) -> ProfileMoveResult:
    from scripts.accounts import pane_moves
    from scripts.agents import stop_results

    preview = _preview_account_move(scope, target, request_id) if saved is None else cast(ModelPreview, json.loads(saved.preview))
    if preview["preview_id"] != preview_id:
        raise ValueError("the preview is stale or belongs to a different request")
    if not preview["eligible"]:
        raise ValueError(preview["reason"])
    with moves.claim_profile_submission(request_id, inputs, preview_id, json.dumps(preview, sort_keys=True)) as submission:
        if submission.result:
            result = cast(ModelPreview, json.loads(submission.result))
            return ProfileMoveResult(result, result.get("exit_code", 0))
        record = staff.initial_snapshot()
        members: list[ProfileMemberResult] = []
        progress = cast(dict[str, ProfileMemberResult | AppliedAccountMove], json.loads(submission.progress)) if submission.progress else {}
        for item in preview.get("members", []):
            previous = progress.get(item["owner"])
            if previous is not None and "applied_pane" not in previous:
                members.append(previous)
                continue
            result = item.copy()
            members.append(result)
            operation = submission.operation_id if len(preview.get("members", [])) == 1 else sha256(
                f"{submission.operation_id}:{item['owner']}".encode()).hexdigest()[:32]
            result["operation_id"] = operation
            result["status"] = "pending"
            row = record.by_id(staff.StaffId(item["owner"]))
            original = item.get("native_session", "")
            applied_id = previous["applied_native"] if previous is not None else original
            if (row is None or not moves.is_profile_member(row, select_role(scope.role).kind)
                    or not scope.member and not is_test_kind(row.kind) or row.current_session not in (original, applied_id)):
                result["reason"] = "the account move owner changed"
                continue
            try:
                family: staff.NativeFamily = "codex" if item["profile"]["family"] == "codex" else "claude"
                if base_kind(row.kind) != "worker" and isinstance(_observe([row])[row.id], SessionResult):
                    peer = _peer_results([row], ["observe"], (SessionState.PANE, SessionState.ABSENT))[row.id]
                    if peer.state is SessionState.PANE:
                        profile = item["profile"]
                        command = ["move-account", family, profile["model"], profile["effort"], target.account,
                                   operation, item.get("actual_account", "")]
                        proof = _peer_results([row], command, tuple(SessionState),
                                              limit=remote.WhileLinkAlive(kind="while link alive"))[row.id]
                        if proof.state is not SessionState.CONFIRMED or proof.account != target.account:
                            result["reason"] = proof.reason or "the destination native account is unproved"
                            if proof.short_reason:
                                result["short_reason"] = proof.short_reason
                            continue
                        result["observed_account"], result["observed_profile"] = proof.account, profile
                        result["status"], result["reason"] = "confirmed", ""
                        progress[row.id] = result
                        submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
                        continue
                applied = previous is not None or (saved is not None and _recorded_account_move(row, operation, target.account))
                destination = accounts.check_profile_switch_account(family, target.account, completed=applied)
                home = destination.home if isinstance(destination, accounts.CodexWorkersAccount) else destination.dir
                client = herdr.Herdr(herdr.shared_session())
                pane = previous["applied_pane"] if previous is not None else ""
                if saved is not None and previous is None and (applied or base_kind(row.kind) != "worker"):
                    candidates = [entry["pane_id"] for entry in client.panes() if entry["session_id"] == applied_id]
                    if len(candidates) == 1:
                        candidate, = candidates
                        if applied or (not _account_move_pending(row, operation)
                                       and _account_process_home(client, candidate, applied_id, family).resolve()
                                       == home.resolve()):
                            pane = candidate
                            applied = True
                if applied and base_kind(row.kind) == "worker" and not pane_moves.finish_worker_authority_claim(
                        row.id, target.account, operation=operation):
                    raise ValueError("move completion unconfirmed")
                if not applied:
                    if saved is not None and not is_test_kind(row.kind):
                        _ = _pilot_profile_account(target.account, settings_from_profile(item["profile"]),
                                                   models_registry.preview_snapshot())
                    outcome = accounts.move_profile_account(row, record, target.account, operation, item.get("actual_account", ""))
                    if isinstance(outcome, stop_results.ClaudeUp) and outcome.account == target.account:
                        pane = outcome.pane_id
                        applied_id = row.current_session if outcome.session_id == row.id else outcome.session_id
                        progress[row.id] = AppliedAccountMove(applied_pane=pane, applied_native=applied_id)
                        submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
                        applied = True
                    elif isinstance(outcome, (accounts.SessionIdlePaneClosed, stop_results.WorkerKeptStopped)):
                        result["status"], result["reason"] = "scheduled", ""
                    else:
                        result["reason"] = accounts.move_result_line(outcome)
                        result["short_reason"] = accounts.move_result_short_reason(outcome)
                if applied:
                    if not pane:
                        raise ValueError("the destination native owner is unproved")
                    observed_home = _account_process_home(client, pane, applied_id, family)
                    if observed_home.resolve() != home.resolve():
                        raise ValueError("the destination native account is unproved")
                    verify_live_pane_profile(client, pane, applied_id, settings_from_profile(item["profile"]))
                    result["observed_profile"] = item["profile"]
                    result["observed_account"] = destination.label
                    result["status"], result["reason"] = "confirmed", ""
            except (OSError, ValueError, staff.StaffRefused, accounts.AccountsError, HerdrFailure) as error:
                result["reason"] = str(error)
            if result["status"] != "pending":
                progress[row.id] = result
                submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
        code = int(any(item["status"] == "pending" for item in members))
        preview["members"] = members
        preview["operation_id"], preview["status"], preview["exit_code"] = submission.operation_id, "pending" if code else "confirmed", code
        if len(members) == 1:
            preview["status"], preview["reason"] = members[0]["status"], members[0]["reason"]
            if "observed_account" in members[0] and "observed_profile" in members[0]:
                preview["observed_account"] = members[0]["observed_account"]
                preview["observed_profile"] = members[0]["observed_profile"]
        if not code:
            moves.finish_profile_submission(submission, json.dumps(preview, sort_keys=True))
        return ProfileMoveResult(preview, code)


def _apply_prepared_profile(scope: ProfileMoveScope, desired: ProfileMoveTarget, prepared: PreparedProfileMove, *,
                            report: bool = True) -> int:
    preview, edit = prepared.preview, prepared.edit
    role, target, configuration = prepared.role, prepared.settings, prepared.configuration
    if not prepared.already_removed and not preview["eligible"]:
        raise ValueError(preview["reason"])
    if edit is not None:
        return _apply_named_edit(edit, prepared.profile_role, preview, prepared.record, report=report)
    if prepared.ad_hoc_role:
        owners, changes = _default_edit(role, desired.model, target, configuration)
        group_edit = models_registry.prepare_group_profile_edit(owners, configuration, changes, role=prepared.profile_role)
        saved = models_registry.apply_group_profile_edit(group_edit)
        if report:
            return _report_profile_save(saved, preview)
        return int(saved.publication == models_registry.RegistryPublication.UNCONFIRMED)
    return _apply_default(scope.role, role, desired.model, target, configuration, staff.initial_snapshot(), revalidate=True)


def _with_default_effort(target: ProfileMoveTarget) -> ProfileMoveTarget:
    if target.remove_override or target.effort:
        return target
    return replace(target, effort=conf.read("set_model").text("default_effort"))


def _document_revision(text: str, key: str) -> str:
    value = registry_rows.values(text).get(("roles", key), "")
    return sha256(value.encode()).hexdigest()


def _save_document_default(prepared: PreparedProfileMove, target: ProfileMoveTarget, preview_id: str) -> str:
    configuration = prepared.configuration
    preview = prepared.preview
    key = preview["key"]
    value = f"{prepared.settings.kind}:{target.model}:{target.effort}"

    def current(text: str) -> bool:
        return registry_rows.values(text).get(("roles", key), "").partition(",")[0].strip() == value

    if preview["preview_id"] != preview_id and not current(configuration.text):
        raise moves.StaleProfilePreview()

    owners, changes = _default_edit(prepared.role, target.model, prepared.settings, configuration)

    def edit(latest: str) -> str:
        if current(latest):
            return latest
        if _document_revision(latest, key) != preview["revision"]:
            raise ValueError("The role default changed after preview.")
        return registry_rows.replay(latest, list(changes), False)

    description = f"Set {prepared.ad_hoc_role} to {target.model} {target.effort}"
    saved = _write_default(configuration, configuration.text, description, edit)
    _check_saved_default(configuration, owners, prepared.settings)
    if isinstance(saved, str):
        return saved
    if saved.publication == models_registry.RegistryPublication.SHARED:
        return ""
    reason = f"Saved locally. Publication {saved.publication}."
    if saved.publication == models_registry.RegistryPublication.UNCONFIRMED:
        reason = "Saved locally. Publication to the other machine is unconfirmed."
    return f"{reason} {saved.detail}".rstrip()


def _apply_document_move(preview_id: str, request_id: str, scope: ProfileMoveScope, target: ProfileMoveTarget,
                         inputs: str, digest: bool, family: str) -> ProfileMoveResult:
    with moves.document_save_lock():
        saved = moves.read_profile_submission(request_id, inputs, preview_id, digest=digest)
        if saved and saved.result:
            result = cast(ModelPreview, json.loads(saved.result))
            return ProfileMoveResult(result, result.get("exit_code", 0))
        target = _with_default_effort(target)
        _validate_profile_target(scope, target)
        prepared = _prepare_profile_move(scope, target, request_id, pilot=True)
        preview = prepared.preview
        if family and preview["profile"]["family"] != family:
            raise ValueError("The selected model belongs to a different family.")
        result = preview.copy()
        result["operation_id"] = uuid4().hex
        try:
            result["reason"] = _save_document_default(prepared, target, preview_id)
            result["status"] = "scheduled"
            code = 0
        except moves.StaleProfilePreview:
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result.update(status="rolled back", reason=str(error))
            code = 1
        preview["preview_id"] = result["preview_id"] = preview_id
        result["exit_code"] = code
        moves.record_document_save(prepared.configuration.path, inputs, preview, result)
        return ProfileMoveResult(result, code)


def _save_pilot_role_default(prepared: PreparedProfileMove, target: ProfileMoveTarget,
                             preview: ModelPreview) -> None:
    configuration = models_registry.preview_snapshot()
    if configuration.path != prepared.configuration.path or not moves.is_profile_pilot_registry(configuration.path):
        raise ValueError("The configured pilot registry changed.")
    owner = models_registry.resolve_profile_owner(prepared.profile_role, "", prepared.record)
    assert isinstance(owner, models_registry.RoleDefaultOwner)
    current = models_registry.resolve_owned_profile(owner, configuration)
    replacement = models_registry.role_profile(prepared.settings.kind, target.model, target.effort)
    if _profile_values(current.settings) not in (preview["actual_profile"], preview["profile"]):
        raise ValueError("The role default changed after preview.")
    default = models_registry.prepare_profile_edit(prepared.profile_role, owner, "", configuration, replacement)
    record = staff.initial_snapshot() if prepared.members else prepared.record
    values = registry_rows.role_values(configuration.text)
    changes = list(default.rows.changes)
    for member in prepared.members:
        address = ("roles", member.edit.key)
        if address not in values:
            continue
        member_owner = models_registry.resolve_profile_owner(member.profile_role, member.row.id, record)
        if member_owner != member.edit.owner or values[address] != member.edit.result.triple.value():
            raise ValueError("A test member profile changed before the default was saved.")
        change = member.edit.rows.changes[-1]
        changes.append(registry_rows.RowChange(change.section, change.key, ""))
    edit = models_registry.prepare_group_profile_edit((owner,), configuration, tuple(changes), role=prepared.profile_role)
    result = models_registry.apply_group_profile_edit(edit)
    if result.publication is models_registry.RegistryPublication.UNCONFIRMED:
        raise ValueError(result.detail)


def _profile_removal_pin(row: staff.StaffRow, family: staff.NativeFamily) -> str:
    group = role_map.member_account_role(moves.member_group(row), family)
    pin = moves.member_pin(row.id, group, test_member=is_test_kind(row.kind))
    return "" if isinstance(pin, moves.FollowMemberGroup) else pin.label


def _switch_pins_account(row: staff.StaffRow, target: ProfileMoveTarget, family: staff.NativeFamily, account: str) -> bool:
    """Pin a selected account, or replace an old pin of a live member that differs from the role account."""
    return bool(target.account) or (not is_test_kind(row.kind)
                                    and _profile_removal_pin(row, family) not in ("", account))


def _verify_switch_profile(member: PreparedProfileMember, expected: ProfileMemberResult, source: str, *,
                           selected_account: bool, pilot: bool) -> None:
    record = staff.authority_snapshot()
    owner = models_registry.resolve_profile_owner(member.profile_role, member.row.id, record)
    configuration = models_registry.current_launch_snapshot()
    current = models_registry.resolve_owned_profile(owner, configuration)
    if _profile_values(current.settings) != expected["profile"] or current.key != source:
        raise ValueError("the destination profile changed before the stop")
    test_role = is_test_kind(member.row.kind)
    if test_role or not selected_account:
        _ = accounts.profile_preview_account(accounts.read_authoritative_role_map(), current.settings.kind,
            moves.member_group(member.row), requested=expected["account"], test_role=test_role)
    if selected_account and (pilot or not test_role):
        _ = _pilot_profile_account(expected["account"], current.settings, configuration)


def _published_profile_member(prepared: PreparedProfileMove) -> PreparedProfileMember | None:
    if len(prepared.members) != 1:
        return None
    member, = prepared.members
    address = ("roles", member.edit.key)
    current = registry_rows.role_values(prepared.configuration.text).get(address)
    return member if _matches_published_profile(current, member.edit) else None


def _matches_published_profile(current: str | None, edit: models_registry.ConditionalProfileEdit) -> bool:
    if current is None:
        return False
    return models_registry.parse_role_profiles(current)[0] == edit.result.triple


def _published_profile_preview(prepared: PreparedProfileMove, request_id: str, inputs: str,
                               preview_id: str) -> ModelPreview | None:
    member = _published_profile_member(prepared)
    path = prepared.configuration.path.resolve()
    if (member is None or path != models_registry.DEFAULT_PATH.resolve()
            or os.environ.get("MODELS_CONFIG_PUBLISH") in ("0", "later")):
        return None
    repo = path.parent.parent
    publication = moves.read_profile_publication(request_id, inputs, preview_id)
    if publication is None:
        return None
    saved, commit = publication
    if main_publish.git(repo, "merge-base", "--is-ancestor", commit, "HEAD").returncode:
        return None
    before = main_publish.git(repo, "show", f"{commit}^:{models_registry.REGISTRY_PATH}")
    after = main_publish.git(repo, "show", f"{commit}:{models_registry.REGISTRY_PATH}")
    cli = main_publish.git(repo, "show", f"{commit}:{models_registry.CLI_PATH}")
    address = ("roles", member.edit.key)
    if (before.returncode or after.returncode or cli.returncode
            or _matches_published_profile(registry_rows.role_values(before.stdout).get(address), member.edit)
            or not _matches_published_profile(registry_rows.role_values(after.stdout).get(address), member.edit)):
        return None
    preview = cast(ModelPreview, json.loads(saved.preview))
    revision = prepared.configuration._replace(text=after.stdout,
        cli=models_registry.CliConfiguration(path.with_name("cli.conf"), cli.stdout)).revision
    preview.update(operation_id=saved.operation_id, revision=revision)
    for expected in preview.get("members", ()):
        expected["revision"] = revision
    return preview


class ProfileRowRollback(TypedDict):
    key: str
    previous: str
    published: str


class ProfileGroupExport(TypedDict):
    operation: str
    members: list[staff.StaffId]
    complete: bool


class ProfileMoveProgress(TypedDict):
    rollback_rows: dict[str, ProfileRowRollback]
    group_exports: list[ProfileGroupExport]
    group_parents: dict[staff.StaffId, staff.StaffId | None]
    idle_account_moves: NotRequired[list[str]]


def _profile_move_progress(saved: moves.ProfileSubmission) -> tuple[ProfileMoveProgress, bool]:
    """Read group progress and identify the main format."""
    fields = cast(dict[str, object], json.loads(saved.progress)) if saved.progress else {}
    if "rollback_rows" in fields:
        return cast(ProfileMoveProgress, cast(object, fields)), False
    progress = ProfileMoveProgress(rollback_rows=cast(dict[str, ProfileRowRollback], fields), group_exports=[], group_parents={})
    return progress, bool(saved.progress)


def _profile_group_parent(row: staff.StaffRow, record: staff.StaffSnapshot) -> staff.StaffId | None:
    parent = record.by_id(row.parent.id) if isinstance(row.parent, staff.ReportsTo) else None
    return parent.id if parent is not None and base_kind(parent.kind) == "unit" else None


@dataclass(frozen=True)
class ProfileSwitchOperation:
    id: str
    previous: str = ""


def _profile_group_operations(progress: ProfileMoveProgress, operation: str, members: tuple[staff.StaffId, ...]
                              ) -> dict[staff.StaffId, ProfileSwitchOperation]:
    parents = progress["group_parents"]
    partitions = set(parents.values())
    partition_operations = {parent: sha256(f"{operation}:worker-parent:{parent or ''}".encode()).hexdigest()[:32]
                            if len(partitions) > 1 else operation for parent in partitions}
    export_members = {export["operation"]: set(export["members"]) for export in progress["group_exports"]}
    operations: dict[staff.StaffId, ProfileSwitchOperation] = {}
    for member in members:
        partition = partition_operations[parents[member]] if member in parents else operation
        exported = export_members.get(partition)
        if exported is not None and member not in exported:
            deferred = sha256(f"{partition}:deferred-worker:{member}".encode()).hexdigest()[:32]
            operations[member] = ProfileSwitchOperation(deferred, partition)
        else:
            operations[member] = ProfileSwitchOperation(partition)
    return operations


def _row_before_open_move(owner: str, key: str, line: str) -> str:
    """Read the row before the last Move of this member, if that Move saved this line and no session used it."""
    for saved in reversed(tuple(moves.profile_submissions())):
        change = _profile_move_progress(saved)[0]["rollback_rows"].get(owner)
        if change is None:
            continue
        members = cast(ModelPreview, json.loads(saved.result)).get("members", []) if saved.result else []
        open_move = all(item["status"] == "scheduled" for item in members if item["owner"] == owner)
        return change["previous"] if open_move and (change["key"], change["published"]) == (key, line) else line
    return line


def _profile_row_rollback(edit: models_registry.ConditionalProfileEdit, original: ProfileMemberResult, *,
                          resumed: bool) -> ProfileRowRollback:
    snapshot = edit.rows.snapshot
    before = snapshot.text
    after = registry_rows.replay(before, list(edit.rows.changes), False)
    change = edit.rows.changes[-1]
    address = (change.section, change.key)
    previous = registry_rows.rows(before).get(address)
    if previous is not None:
        previous_line = previous.line
    else:
        prior = next((row for row in snapshot.rows if row.section == "roles" and row.key == edit.key), None)
        previous_line = f"{change.key}={prior.line.partition('=')[2]}" if prior is not None else ""
    published = registry_rows.rows(after).get(address)
    published_line = published.line if published is not None else ""
    if previous_line == published_line:
        # An earlier request can have published this row before it stopped.
        previous_line = _row_before_open_move(original["owner"], change.key, published_line)
    if resumed and previous_line == published_line and snapshot.revision != original["revision"]:
        inherited_text = registry_rows.replay(before, [registry_rows.RowChange(*address, "")], False)
        inherited_snapshot = snapshot._replace(text=inherited_text, rows=registry_rows.configuration_rows(inherited_text))
        inherited = models_registry.resolve_owned_profile(edit.owner, inherited_snapshot)
        source = original["actual_profile"]
        if _profile_values(inherited.settings) == source:
            # The old preview has a revision but no row. Check the explicit row against that revision.
            explicit = f"{change.key}={inherited.triple.value()}"
            explicit_text = registry_rows.replay(before, [registry_rows.RowChange(*address, explicit)], False)
            previous_line = explicit if snapshot._replace(text=explicit_text).revision == original["revision"] else ""
        else:
            settings = settings_from_profile(source)
            profile = models_registry.role_profile(settings.kind, settings.model, settings.effort)
            previous_line = f"{change.key}={profile.value()}"
    return ProfileRowRollback(key=change.key, previous=previous_line, published=published_line)


@dataclass(frozen=True)
class StagedProfileMember:
    result: ProfileMemberResult
    switch: stop_resume.ProfileSwitchStopped | stop_resume.ProfileSwitchResult


def _profile_switch_outcome(result: ProfileMemberResult, switched: stop_resume.ProfileSwitchResult) -> ProfileMemberResult:
    from scripts.agents import stop_resume

    if isinstance(switched, stop_resume.ProfileSwitchPending):
        result["status"], result["reason"] = "pending", switched.reason
        if switched.short_reason:
            result["short_reason"] = switched.short_reason
    elif isinstance(switched, stop_resume.ProfileSwitchRolledBack):
        result["status"], result["reason"] = "rolled back", switched.reason
        result["observed_profile"] = result["actual_profile"]
    else:
        result["status"], result["reason"] = "confirmed", switched.note
        result["observed_profile"] = result["profile"]
        result["observed_account"] = result["account"]
    return result


def _publish_paused_profile(member: PreparedProfileMember, expected: ProfileMemberResult, operation: str, *,
                            pilot: bool) -> str:
    row = member.row
    group = role_map.member_account_role(moves.member_group(row), member.edit.result.settings.kind)
    test_member = is_test_kind(row.kind)
    profile_pin = pilot if test_member else group == "workers" and row.kind != "worker"
    action = moves.MemberPinAction.PROFILE if profile_pin else moves.MemberPinAction.MOVE
    with staff.row_operation(row.id):
        current = staff.initial_snapshot().by_id(row.id)
        if (current is None or not isinstance(current.paused, staff.Paused)
                or (current.current_session, current.ownership) != (row.current_session, row.ownership)):
            return "the paused member changed before publication"
        if not moves.pin_member(row.id, group, expected["account"], test_member=test_member, action=action,
                                paused_profile=moves.PausedProfilePin(operation, stage=True)):
            return "the destination account changed"
        _ = _publish_named_edit(member.edit, member.profile_role)
        if not moves.pin_member(row.id, group, expected["account"], test_member=test_member, action=action,
                                paused_profile=moves.PausedProfilePin(operation, stage=False)):
            return "the destination account changed"
    return ""


def _apply_profile_member(member: PreparedProfileMember, expected: ProfileMemberResult, prepared: PreparedProfileMove,
                          target: ProfileMoveTarget, operation: ProfileSwitchOperation,
                          rollback_rows: dict[str, ProfileRowRollback], *, submission: moves.ProfileSubmission,
                          published: bool, retain_claim: bool, legacy_group: bool, idle_account_move: bool,
                          save_idle_account_move: Callable[[staff.StaffId], None]
                          ) -> ProfileMemberResult | StagedProfileMember:
    from scripts.accounts import pane_moves
    from scripts.agents import stop_results, stop_resume

    result = expected.copy()
    result["operation_id"] = operation.id
    row = member.row
    before = settings_from_profile(expected["actual_profile"])
    settings = settings_from_profile(expected["profile"], member.edit.result.settings.service_tier)
    source = member.edit.result.key
    if published:
        proof = _profile_account_proof(row, settings)
        if proof.state is not SessionState.CONFIRMED or proof.account != expected["account"]:
            result["status"], result["reason"] = "pending", proof.reason or "the native account is unconfirmed"
            return result
        result.update(status="confirmed", reason="", observed_account=proof.account, observed_profile=expected["profile"])
        return result
    keep_worker_account = (row.kind == "worker" and bool(target.account)
                           and target.account == expected.get("actual_account"))
    program_changes = before.kind != settings.kind
    saves_only = isinstance(row.paused, staff.Paused) or (
        program_changes and pane_moves.program_changes_at_next_task(row, prepared.record))
    if saves_only and program_changes:
        try:
            saves_only = not stop_resume.profile_switch_is_terminal(row, operation.id)
        except (OSError, ValueError) as error:
            return _profile_switch_outcome(result, stop_resume.ProfileSwitchPending(str(error)))
    if saves_only:
        if program_changes and not legacy_group:
            claim = moves.read_member_move_claims(row.id).admitted
            if isinstance(claim, moves.MemberMoveClaim) and claim.request.driver is moves.ProfileFamilyMove.SWITCH:
                if claim.request.operation in (operation.id, operation.previous):
                    pending = stop_resume.ProfileSwitchPending(
                        f"the member paused during the switch. To finish the move, run `agents resume {staff.command_reference(row)}`.",
                        "The session paused during the move.")
                else:
                    refusal = stop_resume.OpenMoveRefused(row, claim.request)
                    pending = stop_resume.ProfileSwitchPending(str(refusal), refusal.short_reason)
                return _profile_switch_outcome(result, pending)
        if target.account and not program_changes and not keep_worker_account:
            reason = _publish_paused_profile(member, expected, operation.id, pilot=prepared.pilot)
            if reason:
                result["status"], result["reason"] = "pending", reason
                return result
        else:
            _ = _publish_named_edit(member.edit, member.profile_role)
        if program_changes and _switch_pins_account(row, target, settings.kind, expected["account"]):
            group = role_map.member_account_role(moves.member_group(row), settings.kind)
            profile_pin = prepared.pilot if is_test_kind(row.kind) else group == "workers"
            action = moves.MemberPinAction.PROFILE if profile_pin else moves.MemberPinAction.MOVE
            if not moves.pin_member(row.id, group, expected["account"], test_member=is_test_kind(row.kind), action=action):
                result["status"], result["reason"] = "pending", "the destination account changed"
                return result
        result["observed_profile"] = expected["actual_profile"]
        result["status"] = "scheduled"
        return result
    if program_changes:
        configuration = models_registry.proposed_profile_configuration(member.edit.rows)
        rollback = rollback_rows[row.id]
        switch = (partial(stop_resume.stop_profile_switch, previous_operation=operation.previous, preflight_checked=True)
                  if retain_claim else partial(stop_resume.switch_profile, legacy_group=legacy_group))
        publication = submission if target.model and not retain_claim and len(prepared.members) == 1 else None
        switched = switch(row, prepared.record, settings, expected["account"], operation.id,
            expected["revision"], before,
            publish_profile=lambda: _publish_named_edit(member.edit, member.profile_role, submission=publication),
            verify_profile=lambda: _verify_switch_profile(member, expected, source, selected_account=bool(target.account),
                                                          pilot=prepared.pilot),
            restore_profile=partial(stop_resume.replace_model_row, rollback["key"], rollback["published"], rollback["previous"]),
            pin_account=_switch_pins_account(row, target, settings.kind, expected["account"]),
            retain_claim=retain_claim, configuration=configuration)
        if retain_claim:
            return StagedProfileMember(result, switched)
        assert not isinstance(switched, stop_resume.ProfileSwitchStopped)
        return _profile_switch_outcome(result, switched)
    else:
        if target.account and not idle_account_move:
            proof = _profile_account_proof(row, settings)
            if (proof.state is SessionState.ABSENT and expected.get("actual_account") == expected["account"]
                    and base_kind(row.kind) == "worker"):
                if keep_worker_account:
                    from scripts.agents import member_launch

                    assert isinstance(row.role, staff.KnownWorkerRole)
                    launch = member_launch.worker_launch(row.role.value, settings.kind, member=row,
                        configuration=models_registry.proposed_profile_configuration(member.edit.rows))
                    result["account"] = launch.account.label
                _ = _publish_named_edit(member.edit, member.profile_role)
                result["status"], result["reason"] = "scheduled", ""
                return result
            if not keep_worker_account and proof.account != expected["account"]:
                proof = _profile_account_proof(row, before)
            if not keep_worker_account and proof.account != expected["account"]:
                if prepared.pilot and settings.kind == "codex" and is_test_kind(row.kind):
                    selection = moves.member_move_revision("workers", member=row.id, test_member=True)
                    if not selection or not moves.pin_member(row.id, "workers", expected["account"], test_member=True,
                                                             action=moves.MemberPinAction.PROFILE, expected_revision=selection):
                        result["status"], result["reason"] = "pending", "the destination account changed"
                        return result
                moved = accounts.move_profile_account(row, prepared.record, expected["account"], operation.id,
                                                      expected.get("actual_account", ""))
                if (isinstance(moved, accounts.SessionIdlePaneClosed)
                        or isinstance(moved, stop_results.WorkerKeptStopped) and moved.saved_account == expected["account"]):
                    save_idle_account_move(row.id)
                    idle_account_move = True
                elif not isinstance(moved, stop_results.ClaudeUp):
                    result["status"], result["reason"] = "pending", accounts.move_result_line(moved)
                    result["short_reason"] = accounts.move_result_short_reason(moved)
                    return result
                else:
                    proof = _profile_account_proof(row, before)
                    if proof.state is not SessionState.CONFIRMED or proof.account != expected["account"]:
                        result["status"], result["reason"] = "pending", proof.reason or "the native account is unconfirmed"
                        return result
        if idle_account_move:
            _ = _publish_named_edit(member.edit, member.profile_role)
            result["status"], result["reason"] = "scheduled", ""
            return result
        publication = submission if target.model and not target.account and len(prepared.members) == 1 else None
        code = _apply_named_edit(member.edit, member.profile_role, prepared.preview, prepared.record, report=False,
                                 submission=publication)
        if code:
            result["status"], result["reason"] = "pending", "the native profile is unconfirmed"
            return result
        proof = _profile_account_proof(row, settings)
        if proof.state is SessionState.ABSENT and not target.account:
            result["status"], result["reason"] = "scheduled", ""
            return result
        if proof.state is not SessionState.CONFIRMED or proof.account != expected["account"]:
            result["status"], result["reason"] = "pending", proof.reason or "the native account is unconfirmed"
            return result
        if target.account and not keep_worker_account and base_kind(row.kind) == "worker" and not pane_moves.finish_worker_authority_claim(
                row.id, expected["account"], operation=operation.id):
            result["status"], result["reason"] = "pending", "move completion unconfirmed"
            return result
        result["observed_account"] = proof.account
    result["status"], result["reason"] = "confirmed", ""
    result["observed_profile"] = expected["profile"]
    return result


def _profile_family_changes(member: ProfileMemberResult) -> bool:
    return member["actual_profile"]["family"] != member["profile"]["family"]


def _switch_request(member: ProfileMemberResult, operation: str) -> moves.MemberMoveRequest:
    return moves.MemberMoveRequest(operation, member["revision"], member["account"], moves.ProfileFamilyMove.SWITCH)


def _finish_group_profile_switch(scope: ProfileMoveScope, result: ModelPreview, submission: moves.ProfileSubmission) -> None:
    """Release group claims after the submission saves a terminal result."""
    if scope.member:
        return
    requests = {staff.StaffId(member["owner"]): _switch_request(member, member["operation_id"] or submission.operation_id)
                for member in result.get("members", [])
                if member["status"] in ("confirmed", "rolled back") and _profile_family_changes(member)}
    if requests and not _profile_move_progress(submission)[1]:
        moves.finish_profile_switch_group(requests)


def _complete_profile_group(staged: list[ProfileMemberResult | StagedProfileMember], operation: str,
                            submission: moves.ProfileSubmission, progress: ProfileMoveProgress
                            ) -> tuple[list[ProfileMemberResult], moves.ProfileSubmission]:
    from scripts.agents import stop_resume

    export = next((entry for entry in progress["group_exports"] if entry["operation"] == operation), None)
    export_failure = None
    members = [staff.StaffId(member.result["owner"]) for member in staged if isinstance(member, StagedProfileMember)
               and isinstance(member.switch, stop_resume.ProfileSwitchStopped) and member.switch.needs_export]
    if members and (export is None or not export["complete"]):
        if export is None:
            export = ProfileGroupExport(operation=operation, members=members, complete=False)
            progress["group_exports"].append(export)
            submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
        try:
            stop_resume.export_profile_switch(operation, tuple(export["members"]))
        except ValueError as error:
            export_failure = stop_resume.ProfileSwitchPending(str(error))
        else:
            export["complete"] = True
            submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
    outcomes: list[ProfileMemberResult] = []
    for member in staged:
        if isinstance(member, StagedProfileMember):
            switch = member.switch
            if isinstance(switch, stop_resume.ProfileSwitchStopped):
                switch = export_failure if export_failure is not None and switch.needs_export else switch.start()
            outcomes.append(_profile_switch_outcome(member.result, switch))
        else:
            outcomes.append(member)
    return outcomes, submission


def _apply_profile_members(prepared: PreparedProfileMove, expected: dict[str, ProfileMemberResult],
                           target: ProfileMoveTarget, submission: moves.ProfileSubmission, *, retain_claim: bool,
                           resumed: bool, published: bool) -> tuple[list[ProfileMemberResult], moves.ProfileSubmission]:
    from scripts.agents import stop_resume
    from scripts.backup.state_backup import BackupRefused

    legacy_group = False
    if retain_claim:
        progress, legacy_group = _profile_move_progress(submission)
        retain_claim = not legacy_group
    else:
        progress, _ = _profile_move_progress(submission)
    rollback_rows = progress["rollback_rows"]
    idle_account_moves = progress.get("idle_account_moves", [])

    def save_idle_account_move(owner: staff.StaffId) -> None:
        nonlocal submission
        idle_account_moves.append(owner)
        progress["idle_account_moves"] = idle_account_moves
        submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
    if not submission.progress:
        rollback_rows.update({str(member.row.id): _profile_row_rollback(member.edit, expected[member.row.id], resumed=resumed)
                              for member in prepared.members if _profile_family_changes(expected[member.row.id])})
        if retain_claim:
            progress["group_parents"] = {member.row.id: _profile_group_parent(member.row, prepared.record)
                                         for member in prepared.members if _profile_family_changes(expected[member.row.id])}
            submission = moves.record_profile_submission_progress(submission, json.dumps(progress, sort_keys=True))
        elif rollback_rows:
            submission = moves.record_profile_submission_progress(submission, json.dumps(rollback_rows, sort_keys=True))

    switch_members = tuple(member.row.id for member in prepared.members if _profile_family_changes(expected[member.row.id]))
    operations = _profile_group_operations(progress, submission.operation_id, switch_members)
    default_operation = ProfileSwitchOperation(submission.operation_id)
    groups: dict[ProfileSwitchOperation, list[PreparedProfileMember]] = {}
    for member in prepared.members:
        operation = operations.get(member.row.id, default_operation)
        groups.setdefault(operation, []).append(member)
    outcomes: dict[str, ProfileMemberResult] = {}
    for operation, members in groups.items():
        preflight: list[staff.StaffId] = []
        refused: dict[staff.StaffId, stop_resume.ProfileSwitchPending] = {}
        if retain_claim:
            for member in members:
                row = member.row
                if row.id not in operations or isinstance(row.paused, staff.Paused):
                    continue
                try:
                    if stop_resume.profile_switch_needs_preflight(row, operation.id, previous_operation=operation.previous):
                        preflight.append(row.id)
                except (OSError, ValueError) as error:
                    refused[row.id] = stop_resume.ProfileSwitchPending(str(error))
        if preflight:
            try:
                stop_resume.preflight_profile_switch(tuple(preflight))
            except BackupRefused as error:
                refused.update(dict.fromkeys(preflight, stop_resume.ProfileSwitchPending(str(error))))
        staged: list[ProfileMemberResult | StagedProfileMember] = []
        for member in members:
            expected_result = expected[member.row.id]
            refusal = refused.get(member.row.id)
            if refusal is not None:
                result = expected_result.copy()
                result["operation_id"] = operation.id
                staged.append(_profile_switch_outcome(result, refusal))
            else:
                staged.append(_apply_profile_member(member, expected_result, prepared, target, operation, rollback_rows,
                                                    submission=submission, published=published,
                                                    retain_claim=retain_claim, legacy_group=legacy_group,
                                                    idle_account_move=member.row.id in idle_account_moves,
                                                    save_idle_account_move=save_idle_account_move))
        completed, submission = _complete_profile_group(staged, operation.id, submission, progress)
        outcomes.update((item["owner"], item) for item in completed)
    return [outcomes[member.row.id] for member in prepared.members], submission


def apply_move(preview_id: str, request_id: str, *, scope: ProfileMoveScope, target: ProfileMoveTarget,
               digest: bool = False, family: str = "", pilot: bool = False,
               admission: AbstractContextManager[None] | None = None) -> ProfileMoveResult:
    """Apply the bound submission or return its saved terminal result."""
    if not preview_id or not request_id:
        raise ValueError("a preview ID and a request ID are required")
    account_only = not target.model and bool(target.account) and not target.remove_override
    if not account_only and pilot and _is_live_role(scope):
        return _apply_role_move(preview_id, request_id, scope, target, digest=digest, family=family, admission=admission)
    inputs = profile_submission_inputs(scope, target)
    if pilot and not scope.member and not account_only and _profile_role(scope.role)[1]:
        return _apply_document_move(preview_id, request_id, scope, target, inputs, digest, family)
    saved = moves.read_profile_submission(request_id, inputs, preview_id, digest=digest and not account_only)
    worker = scope.member if scope.role == "worker" else ""
    if worker and saved is None:
        recover_idle_worker_saves(worker)
    if worker and account_only and saved and saved.progress and not saved.result:
        progress = cast(dict[str, dict[str, str]], json.loads(saved.progress))
        if progress.get(worker, {}).get("status") == "scheduled":
            recover_idle_worker_saves(worker)
            saved = moves.read_profile_submission(request_id, inputs, preview_id)
            if not saved or not saved.result:
                raise ValueError("the profile move request is in progress")
    if saved is None or not saved.result:
        try:
            if account_only:
                outcome = _apply_account_move(preview_id, request_id, scope, target, inputs, saved)
            else:
                outcome = _apply_profile_move(preview_id, request_id, scope, target, inputs, saved, digest, family, pilot, admission)
            if not worker or saved is None or outcome.report.get("status") != "pending":
                return outcome
        except (OSError, ValueError, staff.StaffRefused) as error:
            if not worker or saved is None:
                raise
            outcome = error
        recover_idle_worker_saves(worker, request_id)
        saved = moves.profile_submission_for_request(request_id)
        if not saved or not saved.result:
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
    result = cast(ModelPreview, json.loads(saved.result))
    if not account_only:
        _finish_group_profile_switch(scope, result, saved)
    return ProfileMoveResult(result, result.get("exit_code", 0))


def _apply_profile_move(preview_id: str, request_id: str, scope: ProfileMoveScope, target: ProfileMoveTarget,
                        inputs: str, saved: moves.ProfileSubmission | None, digest: bool, family: str, pilot: bool,
                        admission: AbstractContextManager[None] | None) -> ProfileMoveResult:
    pilot_role = pilot and not scope.member
    original = cast(ModelPreview, json.loads(saved.preview)) if saved is not None else None
    if original is not None and not target.effort and not target.remove_override:
        target = replace(target, effort=original["profile"]["effort"])
    target = _with_default_effort(target)
    _validate_profile_target(scope, target)
    removal_id = preview_id
    if digest and target.remove_override:
        removal_id = original["preview_id"] if original is not None else ""
    prepared = _prepare_profile_move(scope, target, request_id, removal_id, pilot=pilot,
                                     saved_preview=NoSavedPreview.CURRENT if original is None else original)
    preview = prepared.preview
    if family and preview["profile"]["family"] != family:
        raise ValueError("The selected model belongs to a different family.")
    prepared_id = moves.profile_preview_digest(preview["preview_id"]) if digest else preview["preview_id"]
    if original is None:
        if prepared_id != preview_id:
            recovered = (_published_profile_preview(prepared, request_id, inputs, preview_id)
                         if target.model and scope.member else None)
            if recovered is None:
                raise moves.StaleProfilePreview()
            preview = recovered
        if not preview["eligible"]:
            raise ValueError(preview["reason"])
        if prepared.ad_hoc_role and not pilot_role:
            return ProfileMoveResult(preview, _apply_prepared_profile(scope, target, prepared, report=False))
    else:
        if (not original.get("members") and prepared_id != preview_id and
                (preview["actual_profile"] != original["profile"] or preview["profile"] != original["profile"]
                 or preview["key"] != original["key"] or preview["account"] != original["account"])):
            raise ValueError("the profile move target has changed")
        preview = original
    published_operation = preview.get("operation_id", "")
    published = bool(published_operation)
    if published and _published_profile_member(prepared) is None:
        raise ValueError("the profile move target has changed")
    expected_members = {item["owner"]: item for item in preview.get("members", [])}
    if set(expected_members) != {item.row.id for item in prepared.members}:
        raise ValueError("the profile move members changed")
    if saved is None and not published:
        from scripts.agents import restart, worker_switch

        for member in prepared.members:
            expected = expected_members[member.row.id]
            family = member.edit.result.settings.kind
            if isinstance(member.row.paused, staff.Paused):
                continue
            if expected["actual_profile"]["family"] != family:
                if worker_switch.saves_setting_only(member.row, prepared.record):
                    continue
                configuration = models_registry.proposed_profile_configuration(member.edit.rows)
                _ = restart.prepare_profile_switch(member.row, prepared.record, member.edit.result.settings,
                                                   expected["account"], preview_id, configuration=configuration)
            elif target.account:
                _ = accounts.check_profile_switch_account(family, expected["account"])
    elif saved is not None and not published:
        from scripts.agents import stop_resume

        switch_members = tuple(item.row.id for item in prepared.members if _profile_family_changes(expected_members[item.row.id]))
        operations = _profile_group_operations(_profile_move_progress(saved)[0], saved.operation_id, switch_members) if (
            prepared.members and not scope.member) else {}
        default_operation = ProfileSwitchOperation(saved.operation_id)
        for item in prepared.members:
            expected = expected_members[item.row.id]
            operation = operations.get(item.row.id, default_operation)
            if item.result["profile"] == expected["profile"]:
                if item.result["account"] == expected["account"]:
                    continue
                if (isinstance(item.row.paused, staff.Paused) and target.account
                        and moves.paused_profile_operation(item.row.id, moves.member_group(item.row)) == operation.id):
                    continue
            if not stop_resume.profile_switch_is_fenced(item.row, operation.id, previous_operation=operation.previous):
                raise ValueError("the profile move target has changed")
    frozen = json.dumps(preview, sort_keys=True)
    with moves.claim_profile_submission(request_id, inputs, preview_id, frozen, operation_id=published_operation,
                                        digest=digest, admission=admission) as submission:
        if submission.result:
            result = cast(ModelPreview, json.loads(submission.result))
            _finish_group_profile_switch(scope, result, submission)
            return ProfileMoveResult(result, result.get("exit_code", 0))
        report = preview.copy()
        report["operation_id"] = submission.operation_id
        terminal = True
        if prepared.members:
            outcomes, submission = _apply_profile_members(prepared, expected_members, target, submission,
                retain_claim=not scope.member, resumed=saved is not None, published=published)
            report["members"] = outcomes
            terminal = all(item["status"] != "pending" for item in outcomes)
            code = int(any(item["status"] in ("pending", "rolled back") for item in outcomes))
            if len(outcomes) == 1:
                only = outcomes[0]
                report["status"], report["reason"] = only["status"], only["reason"]
                if only["status"] == "scheduled":
                    report["account"] = only["account"]
                observed = only.get("observed_profile")
                if observed is not None:
                    report["observed_profile"] = observed
                if "observed_account" in only:
                    report["observed_account"] = only["observed_account"]
        elif not pilot_role:
            code = _apply_prepared_profile(scope, target, prepared, report=False)
            terminal = code == 0
        else:
            code = 0
        if pilot_role and scope.role != "worker" and terminal and code == 0:
            _save_pilot_role_default(prepared, target, preview)
            if not prepared.members:
                report["status"] = "scheduled"
        if "status" not in report:
            report["status"] = "pending" if not terminal else "rolled back" if code else "confirmed"
        report["exit_code"] = code
        if terminal:
            moves.finish_profile_submission(submission, json.dumps(report, sort_keys=True))
            _finish_group_profile_switch(scope, report, submission)
        return ProfileMoveResult(report, code)


def run(role_name: str, model: str, effort: str, *, member: str = "", account: str = "", request_id: str = "",
        preview_id: str = "", dry_run: bool = False, remove_override: bool = False) -> int:
    scope = ProfileMoveScope(role_name, member)
    requested = ProfileMoveTarget(model, effort, account, remove_override)
    if model and account and _is_live_role(scope):
        operation_request = request_id if dry_run else request_id or uuid4().hex
        if dry_run:
            preview = preview_move(scope, requested, operation_request, pilot=True)
            if preview_id and preview_id != preview["preview_id"]:
                raise moves.StaleProfilePreview()
            print(json.dumps(preview, sort_keys=True))
            return 0
        if not preview_id:
            saved = moves.profile_submission_for_request(request_id) if request_id else None
            preview_id = (saved.preview_id if saved is not None
                          else preview_move(scope, requested, operation_request, pilot=True)["preview_id"])
        result = apply_move(preview_id, operation_request, scope=scope, target=requested, pilot=True)
        print(json.dumps(result.report, sort_keys=True))
        return result.exit_code
    submitting = bool(preview_id and request_id and not dry_run)
    group_move = moves.profile_submission_for_request(request_id) if submitting and not member else None
    if member and not model and account and dry_run:
        print(json.dumps(preview_move(scope, requested, request_id), sort_keys=True))
        return 0
    if submitting and (member or group_move is not None):
        result = apply_move(preview_id, request_id, scope=scope, target=requested,
                            pilot=group_move is not None and bool(group_move.pilot))
        print(json.dumps(result.report, sort_keys=True))
        return result.exit_code
    member_record = staff.initial_snapshot() if member else None
    switch_member = member_record is not None and _is_switch_member(member, member_record)
    target = _with_default_effort(requested)
    _validate_profile_target(scope, target)
    if not (member or request_id or preview_id or dry_run):
        role, _ad_hoc_role = _profile_role(role_name)
        configuration = models_registry.edit_base({**os.environ, models_registry.OPERATION_ENVIRONMENT[1]: ""})
        settings = models_registry.requested_model(model, target.effort, configuration)
        return _apply_default(role_name, role, model, settings, configuration, staff.initial_snapshot())
    if switch_member and member_record is not None and not request_id and not dry_run and not _profile_role(role_name)[1]:
        role, _ = _profile_role(role_name)
        _require_continuing_profile_member(member_record, member, role)
        owner = models_registry.resolve_profile_owner(next(iter(role.worker_roles), role.kind), member, member_record)
        if isinstance(owner, models_registry.EnrolledProfileOwner):
            claim = moves.read_member_move_claims(staff.StaffId(owner.staff_id)).admitted
            if isinstance(claim, moves.MemberMoveClaim) and claim.request.driver is moves.ProfileFamilyMove.SWITCH:
                saved = moves.find_open_profile_submission(claim.request.operation, profile_submission_inputs(scope, requested))
                if saved is not None:
                    result = apply_move(saved.preview_id, saved.request_id, scope=scope, target=requested)
                    print(json.dumps(result.report, sort_keys=True))
                    return result.exit_code
    prepared = _prepare_profile_move(scope, target, request_id, preview_id, test_worker_group=False, member_record=member_record)
    if preview_id and preview_id != prepared.preview["preview_id"]:
        raise ValueError("the preview is stale or belongs to a different request")
    program_changes = any(_profile_family_changes(item.result) for item in prepared.members)
    if dry_run:
        print(json.dumps(prepared.preview, sort_keys=True))
        if remove_override and program_changes and any(item.row.kind in staff.LIVE_SWITCH_KINDS for item in prepared.members):
            print("A new conversation starts. It reads the old conversation first.", file=sys.stderr)
        return 0
    if (switch_member and program_changes) or (account and prepared.members):
        operation_request = request_id or uuid4().hex
        preview = prepared.preview if request_id else preview_move(scope, requested, operation_request)
        result = apply_move(preview["preview_id"], operation_request, scope=scope, target=requested)
        print(json.dumps(result.report, sort_keys=True))
        return result.exit_code
    if account:
        raise ValueError("an account submission requires a request ID and preview ID")
    return _apply_prepared_profile(scope, target, prepared)


def report_error(error: Exception) -> int:
    print(f"{COMMAND}: {error}", file=sys.stderr)
    return 2


def _named_member(member: str, record: staff.StaffSnapshot) -> staff.StaffRow | staff.UnresolvedStaffName:
    if "/" in member:
        return record.by_path(member) or staff.UnresolvedStaffName.UNLISTED
    return record.resolve_member_reference(member)


def is_account_member(role_name: str, member: str) -> bool:
    """Accept account arguments for a continuing member of the requested role."""
    role, ad_hoc = _profile_role(role_name)
    row = _named_member(member, staff.initial_snapshot())
    return (not ad_hoc and isinstance(row, staff.StaffRow)
            and moves.is_profile_member(row, next(iter(role.worker_roles), role.kind)))


def is_test_member_name(member: str, record: staff.StaffSnapshot) -> bool:
    """Check the stored kind for test profiles."""
    row = _named_member(member, record)
    return isinstance(row, staff.StaffRow) and is_test_kind(row.kind)


def _is_switch_member(member: str, record: staff.StaffSnapshot) -> bool:
    """Check for a member that can move between Claude and Codex."""
    row = _named_member(member, record)
    return isinstance(row, staff.StaffRow) and (is_test_kind(row.kind) or row.kind in staff.LIVE_SWITCH_KINDS)
