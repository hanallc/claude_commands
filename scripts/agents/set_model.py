"""Set a staff role's model default and verify the change in each live pane."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import NotRequired, TypedDict, cast

from scripts.accounts import accounts, moves, role_map
from scripts.agents import remote, worker_lifecycle
from scripts.herdr import herdr
from scripts.lib import codex_models_cache, conf, models_registry, operation_deadline, registry_rows, session_footer
from scripts.lib.transcripts import open_transcript
from scripts.message import codex_daemon
from scripts.production import session_staff, staff, unit_lookup, worker_admission
from scripts.production.development_roles import is_test_role
from scripts.production.session_pane import HerdrFailure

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
ORDINARY_WORKER_ROLES: tuple[staff.WorkerRole, ...] = ("impl", "test", "fix", "review")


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
    for role in staff.WORKER_ROLES:
        if role == singular:
            return Role("worker", (role,))
    raise ValueError(f"Unknown role {word}. Valid roles: {', '.join((*ROLE_KINDS, *staff.WORKER_ROLES))}")


def role_rows(record: staff.StaffSnapshot, role: Role) -> list[staff.StaffRow]:
    return sorted(
        (row for row in staff.active(record, role.kind)
         if not row.awaits_legacy_removal
         and (not role.worker_roles
              or isinstance(row.role, staff.KnownWorkerRole) and row.role.value in role.worker_roles)),
        key=lambda row: (row.name, row.id),
    )


def _change(section: str, key: str, value: str) -> registry_rows.RowChange:
    return registry_rows.RowChange(section, key, f"{key}={value}")


def default_changes(role: Role, word: str, target: models_registry.LaunchSettings) -> list[registry_rows.RowChange]:
    pair = f"{word}:{target.effort}"
    profile = f"{target.kind}:{pair}"
    if role.kind == "producer":
        return [_change(*models_registry.PRODUCER_PROFILE_ROW, profile)]
    if role.kind in ("unit", "showrunner"):
        key = "director" if role.kind == "unit" else "showrunner"
        return [_change(f"production.{target.kind}", key, pair)]
    changes: list[registry_rows.RowChange] = []
    for task in role.worker_roles or staff.WORKER_ROLES:
        if task in DESIGN_TASKS:
            if target.kind == "codex":
                changes.append(_change("design_roles.codex", DESIGN_TASKS[task], pair))
            elif role.worker_roles:
                raise ValueError(f"{task} sessions start on Codex. Choose a Codex model.")
        else:
            changes.append(_change(f"direct.{target.kind}", task, pair))
            changes.append(_change("assignments", f"direct.{task}", target.kind))
    return changes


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
        process = client.native_pane_process(pane, "codex", operation_deadline.remaining(herdr.PROGRAM_TIMEOUT_SECONDS))
        if process.current_identity != identity:
            raise HerdrFailure(f"{pane}: the conversation changed", "wrong_target")
        home = _process_home(process.environment, "CODEX_HOME", "codex")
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


def _process_home(environment: Mapping[str, str], variable: str, kind: str) -> Path:
    directory = environment.get(variable)
    home = Path(directory) if directory else Path(environment.get("HOME", "")) / f".{kind}"
    if not home.is_absolute():
        raise ValueError(f"the selected pane's {kind.title()} account is unresolved")
    return home


def _claude_pane_profile(client: herdr.Herdr, pane: str, terminal: str, identity: str) -> session_footer.ScreenModel:
    return session_footer.current_claude_model(client.command_footer(pane, terminal, target=identity, codex=False))


def _wait_for_claude_model(client: herdr.Herdr, pane: str, terminal: str, identity: str,
                           wanted: session_footer.ScreenModel, interval: float, deadline: float, *, require_effort: bool) -> str:
    while time.monotonic() < deadline:
        try:
            current = _claude_pane_profile(client, pane, terminal, identity)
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
    fields = {field.strip() for line in footer for field in line.split(" · ")}
    return any(f"{label} {effort}{tier}" in fields for label in labels for tier in ("", " fast", " standard", " flex"))


def verify_live_pane_profile(client: herdr.Herdr, pane: str, identity: str,
                             settings: models_registry.LaunchSettings) -> None:
    """Check the model and effort the verified pane shows now."""
    terminal = client.command_terminal(pane)
    process = client.native_pane_process(pane, settings.kind, operation_deadline.remaining(herdr.PROGRAM_TIMEOUT_SECONDS))
    if process.current_identity != identity:
        raise HerdrFailure(f"{pane}: the conversation changed", "wrong_target")
    if settings.kind == "claude":
        home = _process_home(process.environment, "CLAUDE_CONFIG_DIR", "claude")
        model = _claude_account_model(settings.model, home, herdr.PROGRAM_TIMEOUT_SECONDS)
        wanted = session_footer.claude_model_key(model)
        visible = (_claude_pane_profile(client, pane, terminal, identity),)
    else:
        home = _process_home(process.environment, "CODEX_HOME", "codex")
        footer = client.command_footer(pane, terminal, target=identity, codex=True)
        wanted = settings.model
        visible = session_footer.current_codex_models(footer, session_footer.codex_models(home))
    if not any(current.model == wanted and (not settings.effort or current.effort == settings.effort)
               for current in visible):
        raise ValueError(f"{pane}: the live profile does not match {settings.model}:{settings.effort or 'native effort'}")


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
            if _claude_pane_profile(client, pane, terminal, identity).model == model:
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
        current = _claude_pane_profile(client, pane, terminal, identity)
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
            pane.place.pane, "claude", operation_deadline.remaining(herdr.PROGRAM_TIMEOUT_SECONDS))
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
    return target._replace(model=_claude_account_model(target.model, Path(config_dir), operation_deadline.remaining()))


def _claude_account_model(model: str, home: Path, timeout: float) -> str:
    environment = {**os.environ, models_registry.OPERATION_ENVIRONMENT[0]: "", "CLAUDE_CONFIG_DIR": str(home)}
    selected = models_registry.claude_model(model, environment, timeout=timeout)
    operation_deadline.check()
    if not TOKEN.fullmatch(selected) or not re.fullmatch(session_footer.CLAUDE_MODEL, selected):
        raise ValueError(f"could not resolve {model} to one Claude model version")
    return selected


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
            case [str() as state, str() as reason] if state in allowed:
                results[row.id] = SessionResult(SessionState(state), reason)
            case _:
                results[row.id] = SessionResult(
                    SessionState.UNKNOWN, error or f"{host} did not report a result for the session")
    return results


def on_remote(arguments: list[str]) -> int:
    """Observe or update the specified conversations on this host."""
    match arguments:
        case ["observe", *identities]:
            target = None
        case ["apply", "claude" | "codex" as family, model, effort, *identities] if (
                TOKEN.fullmatch(model) and (not effort or TOKEN.fullmatch(effort))):
            target = models_registry.LaunchSettings(family, model, effort, "")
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
        if isinstance(owner, unit_lookup.LabeledSession):
            results[row.id] = SessionResult(SessionState.PANE) if target is None else _apply(row, owner, target, checks)
        elif target is not None and owner.state == SessionState.ABSENT:
            results[row.id] = SessionResult(SessionState.FAILED, "the pane stopped before the update")
        else:
            results[row.id] = owner
        results[row.id] = _with_move_cause(row, results[row.id])
        if target is not None:
            result = results.pop(row.id)
            print(json.dumps({row.id: [result.state, result.reason]}), flush=True)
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
                result = _apply(row, here, target, checks)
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
                             SessionState.NO_PANE, SessionState.MOVING), limit={"kind": "while link alive"})
    results.update((row.id, _with_move_cause(row, applied[row.id])) for row in remote_rows)
    return results


def _save(configuration: models_registry.RegistryEditBase, changes: tuple[registry_rows.RowChange, ...],
          description: str, *, report_receipt: bool = True) -> bool:
    """Save the role default with ordinary publication."""
    before = configuration.text
    after = registry_rows.replay(before, list(changes), False)
    if registry_rows.values(before) == registry_rows.values(after):
        return True
    label = "role default"
    try:
        saved = models_registry.save_registry(configuration.path, before, after, description)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{label}: local save failed: {error}", file=sys.stderr)
        print(f"{label}: publication skipped", file=sys.stderr)
        return False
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
        passes = ORDINARY_WORKER_ROLES if configuration.approved_roles or target.kind == "claude" else staff.WORKER_ROLES
        names = role.worker_roles or passes
    owners: list[models_registry.RoleDefaultOwner] = []
    record = staff.StaffSnapshot(())
    for name in names:
        owner = models_registry.resolve_profile_owner(name, "", record)
        assert isinstance(owner, models_registry.RoleDefaultOwner)
        owners.append(owner)
    changes = (
        [_change("roles", owner.key, f"{target.kind}:{model}:{target.effort}") for owner in owners]
        if configuration.approved_roles else default_changes(role, model, target)
    )
    return tuple(owners), tuple(changes)


def _apply_default(role_name: str, role: Role, model: str, target: models_registry.LaunchSettings,
                   configuration: models_registry.RegistryEditBase, record: staff.StaffSnapshot, *,
                   revalidate: bool = False) -> int:
    rows = role_rows(record, role)
    if configuration.approved_roles and role.kind == "worker":
        names = role.worker_roles or ORDINARY_WORKER_ROLES
        rows = [row for row in rows if isinstance(row.role, staff.KnownWorkerRole) and row.role.value in names]
    if role.kind in ("producer", "unit", "showrunner", "worker") and any(
            item.section == "roles" and models_registry.is_named_profile_key(item.key, role.kind)
            for item in configuration.rows):
        rows = [row for row in rows if not _has_named_profile(row, record, configuration)]
    owners, changes = _default_edit(role, model, target, configuration)
    if revalidate:
        edit = models_registry.prepare_group_profile_edit(owners, configuration, changes, role=role.kind)
        registry_ok = _report_default_save(models_registry.apply_group_profile_edit(edit))
        if not registry_ok:
            return 1
    else:
        registry_ok = _save(configuration, changes, f"Set {role_name} to {model} {target.effort}")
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
    if failed or not registry_ok:
        return 1
    print("100 percent")
    return 0


def _has_named_profile(row: staff.StaffRow, record: staff.StaffSnapshot,
                       configuration: models_registry.RegistryEditBase) -> bool:
    if not is_test_role(row.name):
        return False
    if row.kind == "worker" and (not isinstance(row.role, staff.KnownWorkerRole) or row.role.value in DESIGN_TASKS):
        return False
    owner = models_registry.resolve_profile_owner(row.kind, row.id, record)
    return isinstance(owner, models_registry.EnrolledProfileOwner) and models_registry.has_named_profile(owner, configuration)


@dataclass(frozen=True)
class ModelRequest:
    role: str
    model: str
    effort: str
    account: str
    request_id: str
    remove_override: bool


class PreviewProfile(TypedDict):
    family: str
    model: str
    effort: str


class ModelPreview(TypedDict):
    role: str
    key: str
    source: str
    account: str
    requested_account: str
    account_verified: bool
    eligible: bool
    reason: str
    actual_profile: PreviewProfile
    profile: PreviewProfile
    revision: str
    request_id: str
    preview_id: str
    member: NotRequired[str]
    owner: NotRequired[str]
    remove_override: NotRequired[bool]


def _profile_values(settings: models_registry.LaunchSettings) -> PreviewProfile:
    return PreviewProfile(family=settings.kind, model=settings.model, effort=settings.effort)


def preview_move(request: ModelRequest, role: Role, owner: models_registry.ProfileOwner,
                 actual: models_registry.ResolvedProfile, desired: models_registry.LaunchSettings,
                 key: str, source: str,
                 configuration: models_registry.RegistryEditBase) -> ModelPreview:
    """Resolve the requested profile and account against frozen inputs."""
    ad_hoc = request.role in DESIGN_TASKS.values()
    account, reason, account_revision = "", "", ""
    if not ad_hoc:
        group: role_map.ClaudeGroup = (
            "units" if role.kind == "unit" else "producers" if role.kind == "producer" else "showrunners")
        try:
            routes = accounts.read_authoritative_role_map()
            account_revision = role_map.encode_role_map(replace(routes, upcoming_moves=()))
            account = accounts.profile_preview_account(routes, desired.kind, group, requested=request.account,
                                                        claude_worker=role.kind == "worker").label
        except accounts.AccountsError as error:
            reason = str(error)
    preview = ModelPreview(
        role=request.role, key=key, source=source,
        account=account, requested_account=request.account, account_verified=bool(account), eligible=ad_hoc or bool(account),
        reason=reason, actual_profile=_profile_values(actual.settings), profile=_profile_values(desired),
        revision=configuration.revision, request_id=request.request_id, preview_id="")
    fields: list[object] = [preview, request.model, request.effort]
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
    return models_registry.RemoveProfileOverride(key)


def _apply_named_edit(edit: models_registry.ConditionalProfileEdit, profile_role: str, preview: ModelPreview,
                      record: staff.StaffSnapshot) -> int:
    owner = edit.owner
    if not isinstance(owner, (models_registry.AdHocProfileOwner, models_registry.EnrolledProfileOwner)):
        raise ValueError("the edit requires a named profile")
    selector = owner.staff_id if isinstance(owner, models_registry.EnrolledProfileOwner) else owner.name
    saved = models_registry.apply_profile_edit(
        edit, lambda: models_registry.resolve_profile_owner(profile_role, selector, staff.initial_snapshot())
        if isinstance(owner, models_registry.EnrolledProfileOwner) else owner)
    _ = _report_profile_save(saved, preview)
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


def run(role_name: str, model: str, effort: str, *, member: str = "", account: str = "", request_id: str = "",
        preview_id: str = "", dry_run: bool = False, remove_override: bool = False) -> int:
    if remove_override:
        if not member or model or effort or account:
            raise ValueError("--remove-override needs --member and accepts no model, effort or account")
    else:
        effort = effort or conf.read("set_model").text("default_effort")
        if not TOKEN.fullmatch(model) or not TOKEN.fullmatch(effort):
            raise ValueError("model and effort must be single names")
    profile_role_name = role_name.removesuffix("s")
    ad_hoc_role, selected_role = next(
        ((name, task) for task, name in DESIGN_TASKS.items() if profile_role_name in (task, name)),
        ("", role_name))
    role = select_role(selected_role)
    environment = {**os.environ, models_registry.OPERATION_ENVIRONMENT[1]: ""}
    if not (member or request_id or preview_id or dry_run):
        configuration = models_registry.edit_base(environment)
        target = models_registry.requested_model(model, effort, configuration)
        return _apply_default(role_name, role, model, target, configuration, staff.initial_snapshot())

    configuration = models_registry.preview_snapshot(environment)
    scope = ad_hoc_role or next(iter(role.worker_roles), role.kind)
    profile_role = "impl" if scope == "worker" and not member else scope
    record = staff.initial_snapshot() if member and not ad_hoc_role else staff.StaffSnapshot(())
    owner = models_registry.resolve_profile_owner(profile_role, member, record)
    if isinstance(owner, (models_registry.EnrolledProfileOwner, models_registry.AdHocProfileOwner)) and not is_test_role(owner.name):
        raise ValueError(f"{owner.name}: --member requires a test role")
    actual = models_registry.resolve_owned_profile(owner, configuration)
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
    key = edit.key if edit is not None else owner.key
    source = edit.result.key if edit is not None else actual.key if ad_hoc_role and not configuration.approved_roles else key
    preview = preview_move(request, role, owner, actual, target, key, source, configuration)
    if remove_override:
        preview["preview_id"] = (preview_id if already_removed else
                                 _removal_binding(request, owner, configuration, key) + preview["preview_id"])
    if preview_id and preview_id != preview["preview_id"]:
        raise ValueError("the preview is stale or belongs to a different request")
    if dry_run:
        print(json.dumps(preview, sort_keys=True))
        return 0
    if not already_removed and not preview["eligible"]:
        raise ValueError(preview["reason"])
    if edit is not None:
        return _apply_named_edit(edit, profile_role, preview, record)
    if ad_hoc_role:
        owners, changes = _default_edit(role, model, target, configuration)
        if not configuration.approved_roles:
            if not _save(configuration, changes, f"Set {role_name} to {model} {target.effort}", report_receipt=False):
                return 1
            print(json.dumps(preview, sort_keys=True))
            return 0
        group_edit = models_registry.prepare_group_profile_edit(owners, configuration, changes, role=scope)
        return _report_profile_save(models_registry.apply_group_profile_edit(group_edit), preview)
    return _apply_default(role_name, role, model, target, configuration, staff.initial_snapshot(), revalidate=True)


def report_error(error: Exception) -> int:
    print(f"{COMMAND}: {error}", file=sys.stderr)
    return 2
