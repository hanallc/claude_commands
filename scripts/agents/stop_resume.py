"""Stop a session, or resume it on its account in its herdr tab."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import math
import os
import re
import argparse
import json
import select
import socket
import shlex
import signal
import sys
import subprocess
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from collections.abc import Callable, Collection, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from contextvars import ContextVar, copy_context
from io import StringIO, TextIOWrapper
from importlib import import_module
from hashlib import sha256
from functools import cache, cached_property, partial, wraps
from threading import Event, Lock, RLock, Thread
from time import monotonic
from types import MappingProxyType
from typing import TYPE_CHECKING, Concatenate, Literal, Never, Protocol, cast, final, overload, override
from uuid import uuid4

SCRIPTS = Path(__file__).resolve().parents[1]

from scripts.herdr import pane_reader, herdr
from scripts.herdr import herdr_types
from scripts.hooks import compaction_marker, staff_session_identity
from scripts.accounts import accounts, moves, role_map
from scripts.production.staff import STAFF_ROOT
from scripts.whoami import account as account_reader
from scripts.whoami import agent_accounts, note_file
from scripts.claude_to_codex.sync import command_for_family
from scripts.lib import agent_program, agent_scope, build_folders, conf, file_lock, limit_stops, lock_holder, models_registry, nix_env, operation_deadline, registry_rows, session_folder
from scripts.lib.probe_session import PROBE_ENV
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.script_envelope import script_prompt
from scripts.lib.transcripts import open_transcript, transcript_paths
from scripts.message import session_records, session_send
from scripts.agents import code_mode, member_account, member_launch, pane_record, producer_creation, remote, shutdown_failures, shutdown_record, worker_lifecycle
from scripts.agents.launch_names import LaunchNames, LaunchNamesNotRead
from scripts.agents.profile_switch_journal import (
    NoSourceSettings,
    NoProfileRollbackFence as NoProfileRollbackFence,
    ProfileSwitchJournal as ProfileSwitchJournal,
    ProfileSwitchStep as ProfileSwitchStep,
    legacy_destination_owner, saved_switch_pane, settings_from_profile,
)
from scripts.agents.profile_switch_pane import NoSourcePane, ProfileSwitchPane
from scripts.herdr import launch_records, pane_launch
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind, is_test_role
from scripts.production.staff import member_machine as member_machine
from scripts.production.production_doc import EnrolledPaths, ProductionPathsError
from scripts.lib.resume_message import (
    AccountMove, NoAccountMove, NO_ACCOUNT_MOVE, BusyPass, NO_OWN_PASS, WorkersHeld, launcher_prompt, worker_mode,
    ResumeWorkers as ResumeWorkers,
    NO_WORKERS as NO_WORKERS,
    resume_message as resume_message,
    paused_message,
    resume_worker_command as resume_worker_command,
)
from scripts.agents.stop_results import (
    Stopped as Stopped, NotRunning as NotRunning, StopFailed as StopFailed,
    SESSION_WITHOUT_STAFF_ROW, SessionWithoutStaffRow,
    StopUnproved as StopUnproved, IdleRestartBusy,
    ClaudeUp as ClaudeUp, ClaudeStartState, ResumePending as ResumePending, MoveHandedOff as MoveHandedOff, ResumeFailed as ResumeFailed,
    SessionNotFound as SessionNotFound, MoveResult as MoveResult, claude_up_line as claude_up_line,
    NoAccountSaved, NoWorkToStart, ProgramChangeStart, WorkerKeptStopped, WorkerNeedsPaneMove, ResumeResult as ResumeResult, StopResult, SourceRelease, SourceReleased, SourceUnresolved, SourceReleaseUnknown,
)
from scripts.message import sessions

from scripts.agents.stop_results import shutdown_state_root

if TYPE_CHECKING:
    from scripts.agents.shutdown_failures import RestartFailureNotice
    from scripts.agents.restart import ProfileSwitchLaunch, ProfileWorkState, StopReadArguments, StopTargetArguments
    from scripts.herdr import worker_panes
    from scripts.notify.push_texts import RenderedPush
    from scripts.production import unit_lookup, worker
    from scripts.production.staff import StaffRow, StaffSnapshot, ClaudeBackend, CodexBackend, BackendUnavailable, StaffId


@dataclass(frozen=True)
class LiveAccountUnproved(ResumeFailed):
    """A live process has no readable account evidence."""


class RowStarter(Protocol):
    def session_launch(self, identity: str, name: str) -> tuple[Literal["claude", "codex"], dict[str, str], list[str]]: ...
    def producer_resume(self, row: StaffRow, entry: pane_record.PaneLaunch, *,
                        configuration: models_registry.LaunchModelConfiguration | None = None,
                        mode: staff.CodeMode | staff.NoCodeMode | pane_record.ResumeModeSource = pane_record.ResumeModeSource.SAVED
                        ) -> tuple[Literal["claude", "codex"], dict[str, str], list[str]]: ...
    def producer_arguments(self, name: str, settings: models_registry.LaunchSettings,
                           configuration: models_registry.LaunchModelConfiguration) -> list[str]: ...


@dataclass(frozen=True)
class ProducerFirstStart:
    """A configured producer that needs a fresh native conversation."""

    name: str
    folder: Path


@dataclass(frozen=True)
class PendingProducerOpening:
    """A creation request still needs proof of its opening prompt."""

    path: Path
    folder: Path
    since: datetime
    creation: dict[str, object]

    def confirm(self, identity: str) -> None:
        producer_creation.write_record(self.path, {**self.creation, "opening_confirmed": identity})


def _director_opening_path(row: StaffRow) -> Path:
    return shutdown_state_root() / "code-mode-openings" / f"{row.id}.json"


@dataclass(frozen=True)
class RecordedDirectorOpening(code_mode.PendingDirectorOpening):
    """A takeover that retains its source owner and destination host."""

    source_owner: StaffRow = field(kw_only=True)
    destination_host: str = field(kw_only=True)


def pending_director_opening(row: StaffRow) -> code_mode.PendingDirectorOpening | code_mode.DirectorOpeningDelivery:
    path = _director_opening_path(row)
    try:
        fields = pane_reader.json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))), str(path))
    except FileNotFoundError:
        return code_mode.DirectorOpeningDelivery.COMPLETE
    session = staff.native_id(pane_reader.json_text(fields.get("session"), str(path)))
    source = staff.native_id(pane_reader.json_text(fields.get("source"), str(path)))
    if row.current_session not in {source, session}:
        return code_mode.DirectorOpeningDelivery.COMPLETE
    source_pane: code_mode.TakeoverSourcePane | code_mode.NoTakeoverSourcePane = code_mode.NoTakeoverSourcePane.CURRENT
    if "source_pane" in fields:
        pane = pane_reader.json_object(fields["source_pane"], str(path))
        source_pane = code_mode.TakeoverSourcePane(
            pane_reader.json_text(pane.get("server"), str(path)), pane_reader.json_text(pane.get("pane"), str(path)),
            pane_reader.json_text(pane.get("terminal"), str(path)), pane_reader.json_text(pane.get("written_at"), str(path)))
    home = Path(pane_reader.json_text(fields.get("home"), str(path)))
    text = pane_reader.json_text(fields.get("text"), str(path))
    since = datetime.fromisoformat(pane_reader.json_text(fields.get("since"), str(path)))
    if "source_owner" in fields:
        return RecordedDirectorOpening(path, session, home, text, since, source, source_pane,
            source_owner=staff.StaffRow.from_json(fields["source_owner"]),
            destination_host=pane_reader.json_text(fields.get("destination_host"), str(path)))
    return code_mode.PendingDirectorOpening(path, session, home, text, since, source, source_pane)


def takeover_source_pane(publication: pane_launch.LaunchPublication | None
                         ) -> code_mode.TakeoverSourcePane | code_mode.NoTakeoverSourcePane:
    if publication is not None:
        server, pane = publication.path.stem, publication.entry["pane_id"]
        try:
            observed = herdr.Herdr(server).pane_row(pane)
            if not isinstance(observed, pane_reader.NoPane) and isinstance(terminal := observed.get("terminal_id"), str) and terminal:
                return code_mode.TakeoverSourcePane(server, pane, terminal, publication.entry["written_at"])
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
            pass
    return code_mode.NoTakeoverSourcePane.CURRENT


def _unit_takeover_opening(row: StaffRow, record: StaffSnapshot, folder: Path) -> str:
    from scripts.production import unit_config

    command = staff.unit_command(row)
    parent = record.parent_of(row)
    production = f" in production {parent.name}" if parent is not None else ""
    worktree = row.worktree.path if isinstance(row.worktree, staff.PresentWorktree) else folder
    config = unit_config.read(worktree, cleanup=False)
    if isinstance(config, unit_config.UnitConfig) and isinstance(config.plan, unit_config.PlanFile):
        return f"You are the {row.name} unit director{production}. Run {command} {worktree / config.plan.path}."
    command_file = command.removeprefix("/").replace(":", "/")
    return f"You are the {row.name} unit director{production}. Read ~/.claude/commands/{command_file}.md."


def code_mode_opening(row: StaffRow, record: StaffSnapshot, folder: Path, home: Path, switch: code_mode.CodeModeSwitch, *,
                      source_pane: code_mode.TakeoverSourcePane | code_mode.NoTakeoverSourcePane =
                      code_mode.NoTakeoverSourcePane.CURRENT) -> herdr.OpeningPrompt:
    """Bind the new session before sending its role opening."""
    if base_kind(row.kind) == "unit":
        opening = _unit_takeover_opening(row, record, folder)
    elif base_kind(row.kind) == "showrunner":
        opening = (f"/showrunner:produce {row.doc.path} resume" if isinstance(row.doc, staff.LiveDoc) else
                   f"You are the {row.name} showrunner. Read ~/.claude/commands/showrunner/produce.md.")
    else:
        raise ValueError(f"{row.name}: the staff row has no director opening")
    run = str(row.run.path) if isinstance(row.run, staff.OpenRun) else "none"
    text = (f"{opening}\nTake over session {row.current_session}. Transcript {switch.transcript}. Run folder {run}. "
            "Continue as after compaction. Follow ~/.claude/docs/direct/restart_takeover.md.")
    if isinstance(row.paused, staff.Paused):
        text += "\n" + paused_message(row.paused)
    since = datetime.now(timezone.utc)
    path = _director_opening_path(row)

    def publish(transcript: herdr.SessionTranscript) -> None:
        identity = staff.native_id(transcript.session_id)
        if identity == row.current_session:
            raise ValueError("Claude returned the old conversation ID")
        fields: dict[str, object] = {"session": identity, "source": row.current_session,
                                     "home": str(transcript.config_dir), "text": text, "since": since.isoformat()}
        destination = (staff.NativeOwnerStart("claude", remote.local_machine(), since)
                       if isinstance(row.ownership, staff.RecordedOwnership) and is_test_kind(row.kind)
                       else staff.UNPROVED_NATIVE_START)
        if isinstance(destination, staff.NativeOwnerStart):
            fields["source_owner"] = row.to_json()
            fields["destination_host"] = destination.host
        if isinstance(source_pane, code_mode.TakeoverSourcePane):
            fields["source_pane"] = asdict(source_pane)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(path, json.dumps(fields) + "\n", new_file_mode=0o600)
        destination_home = staff.SessionHome(transcript.config_dir.absolute())
        if isinstance(destination, staff.NativeOwnerStart):
            admitted = staff.update_current_session(row.current_session, identity, home=destination_home,
                expected_owner=row, owner_start=destination)
        else:
            admitted = staff.update_current_session(row.current_session, identity, home=destination_home)
        _ = pane_launch.staff_admitted(admitted)

    return herdr.OpeningPrompt(text, herdr.SessionTranscript(home, ""), publish)


class DirectorTakeoverCursor(herdr.TranscriptCursor):
    @override
    def allows_resend(self) -> bool:
        return isinstance(self.readability, herdr.TranscriptReadable)


def confirm_director_opening(row: StaffRow, pending: code_mode.PendingDirectorOpening, live: herdr.LiveConversation,
                             client: herdr.Herdr) -> str:
    """Prove takeover delivery in the new session's pane."""
    for pid in live.pids:
        place = pane_reader.herdr_place_of(pid)
        if not isinstance(place, herdr.HerdrPlace) or place.session != client.session:
            continue
        test_role = is_test_kind(row.kind)
        if test_role and isinstance(pending, RecordedDirectorOpening):
            if (pending.source_owner.id != row.id
                    or staff.worktree_host(pending.destination_host) != staff.worktree_host(remote.local_machine())):
                raise staff.StaffRefused(f"{row.id}: owner changed")
            admitted = staff.update_current_session(pending.source, pending.session,
                home=staff.SessionHome(pending.home.absolute()), expected_owner=pending.source_owner,
                owner_start=staff.NativeOwnerStart("claude", pending.destination_host, pending.since),
                recover_committed=True)
            if row.current_session != pending.session:
                _ = pane_launch.staff_admitted(admitted)
        else:
            if test_role and not isinstance(staff.resolve_owner(staff.StaffSnapshot((row,)), row.id), staff.LegacyOwner):
                raise staff.StaffRefused(f"{row.id}: owner observation was not supplied")
            if row.current_session != pending.session:
                admitted = staff.update_current_session(row.current_session, pending.session,
                    home=staff.SessionHome(pending.home.absolute()))
                _ = pane_launch.staff_admitted(admitted)
        transcript = herdr.SessionTranscript(pending.home, pending.session)
        cursor = DirectorTakeoverCursor(transcript, pending.since)
        text = script_prompt(pending.text)
        if isinstance(cursor.submitted_prompt(text), herdr.PromptSubmitted):
            return place.pane
        if isinstance(cursor.readability, herdr.TranscriptUnreadable):
            raise OSError(f"{pending.session}: the takeover transcript is unreadable")
        composer = client.composer(place.pane)
        draft = isinstance(composer, herdr.ComposerInput) and bool(composer.text.strip())
        if draft and isinstance(composer, herdr.ComposerInput) and not composer.matches(text):
            raise OSError(f"{pending.session}: the pane contains other input")
        opening = herdr.OpeningPrompt(pending.text, transcript, cursor=cursor, may_type=not draft, resend_once=not draft)
        proof = _submit_fresh_opening(client, place.pane, opening, pending.since,
                                      f"opening prompt of {row.name}: not confirmed")
        if isinstance(proof, herdr.PromptNotSubmitted):
            raise OSError(proof.reason)
        return place.pane
    raise OSError(f"{row.name}: no proved pane for the pending takeover prompt")


def _submit_fresh_opening(client: herdr.Herdr, pane: str, opening: herdr.OpeningPrompt,
                          since: datetime, work: str) -> herdr.PromptSubmitOutcome:
    start_seconds = conf.read("shutdown").number("start_seconds")
    began = monotonic()
    proof = client.submit_opening_prompt(pane, opening, since, int(start_seconds * 1000))
    if isinstance(proof, herdr.PromptNotSubmitted):
        _record_start_spent(start_seconds, start_seconds, began, work)
    return proof


@dataclass(frozen=True)
class ConfirmedProducerOpening:
    identity: str


@dataclass(frozen=True)
class ProducerOpeningUnconfirmed:
    """The pane has no saved proof of the opening prompt."""


@dataclass(frozen=True)
class PendingProducerAdmission:
    """A reserved pane whose native conversation still needs staff admission."""

    pane: str
    terminal: str
    kind: Literal["claude", "codex"]
    home: Path
    opening: ConfirmedProducerOpening | ProducerOpeningUnconfirmed = field(default_factory=ProducerOpeningUnconfirmed)
    source_owner: StaffRow | None = field(default=None, kw_only=True)


def _producer_admission_path(name: str) -> Path:
    if not name or Path(name).name != name or name in {".", ".."}:
        raise ValueError("producer name must be one folder name")
    return pane_record.record_directory() / f".producer-admission-{name}"


def producer_admission_record(name: str) -> Path:
    """Locate the validated producer reservation for cleanup."""
    return _producer_admission_path(name)


def _pending_producer_opening(name: str, saved: dict[str, object]) -> PendingProducerOpening | herdr.NoOpeningPrompt:
    path = producer_creation.record_path(name)
    if not saved or isinstance(saved.get("opening_confirmed"), str):
        return herdr.NoOpeningPrompt()
    folder = Path(pane_reader.json_text(saved.get("folder"), "producer folder"))
    stamp = saved.get("opening_since")
    since = datetime.fromisoformat(stamp) if isinstance(stamp, str) else datetime.min.replace(tzinfo=timezone.utc)
    return PendingProducerOpening(path, folder, since, saved)


def producer_folder(name: str) -> Path:
    root = conf.read_or_repository("staff").text("producer_folder_root")
    return Path(root).expanduser() / name


def _producer_start_request(row: StaffRow) -> ProducerFirstStart:
    folder = row.worktree.path if isinstance(row.worktree, staff.PresentWorktree) else producer_folder(row.name)
    return ProducerFirstStart(row.name, folder)


def _reserve_producer_pane(request: ProducerFirstStart, kind: Literal["claude", "codex"], home: Path,
                           client: herdr.Herdr, configuration: models_registry.LaunchModelConfiguration |
                           models_registry.FreshLaunchConfiguration = models_registry.FRESH_LAUNCH_CONFIGURATION
                           ) -> PendingProducerAdmission:
    workspace = conf.read_or_repository("staff").text("producer_workspace")
    environment = (account_reader.named_account_environment(home) if kind == "claude"
                   else member_launch.codex_command(codex_home=home).environment)
    prepared = herdr.prepare_agent_environment(str(request.folder), environment)
    if isinstance(prepared, nix_env.Refused):
        raise OSError(str(prepared))
    if kind == "codex":
        prepared = herdr.codex_environment(prepared)
    environment = prepared.env
    if isinstance(configuration, models_registry.LaunchModelConfiguration) and models_registry.producer_profile_is_bound(
            request.name, configuration):
        environment = configuration.environment(environment)
    pane = client.open_tab(workspace, request.name, str(request.folder), environment)
    row = client.pane_row(pane)
    if isinstance(row, pane_reader.NoPane):
        raise ValueError("reserved producer pane is unavailable")
    return PendingProducerAdmission(row["pane_id"], pane_reader.json_text(row.get("terminal_id"), "producer terminal"),
                                    kind, home)


def _write_producer_reservation(request: ProducerFirstStart, pending: PendingProducerAdmission) -> None:
    write_text_atomic(_producer_admission_path(request.name), json.dumps({
        "pane": pending.pane, "terminal": pending.terminal, "kind": pending.kind,
        "home": str(pending.home), "folder": str(request.folder),
        **({"source_owner": pending.source_owner.to_json()} if pending.source_owner is not None else {}),
        **({"opening_confirmed": pending.opening.identity} if isinstance(pending.opening, ConfirmedProducerOpening) else {})}))


def _save_producer_reservation(request: ProducerFirstStart, pending: PendingProducerAdmission,
                               client: herdr.Herdr) -> None:
    try:
        _write_producer_reservation(request, pending)
    except OSError:
        _ = client.close_tab_confirmed(pending.pane, terminal=pending.terminal)
        raise


def producer_conflicts(name: str, client: herdr.Herdr) -> list[tuple[str, str]]:
    """Find producer conversations through their current native identities."""
    from scripts.message import codex_daemon

    panes = client.panes()
    membership = staff.initial_snapshot()
    member = next((row for row in membership.rows if base_kind(row.kind) == "producer" and row.name == name), None)
    entries = pane_record.read(client.session)
    references = pane_launch.named_references(name, membership, entries)
    evidence = pane_launch.NativePaneEvidence(panes, client.scan_row_panes(membership, [dict(pane) for pane in panes]))
    conflicts: list[tuple[str, str]] = []
    for reference in references:
        if isinstance(reference, pane_launch.StaffLaunchReference):
            owner = membership.by_id(reference.id)
            if owner is None or base_kind(owner.kind) != "producer":
                continue
            identity = str(owner.current_session)
        else:
            identity = reference.session
        for pane in pane_launch.reference_panes(reference, membership, client, entries, evidence=evidence):
            if pane_launch.native_sessions(client, pane):
                conflicts.append((identity, str(pane["pane_id"])))
    registry = session_records.enumerate_running_sessions()
    if isinstance(registry, session_records.RunningSessionDiscoveryFailed):
        raise ValueError(registry.reason)
    if registry.unreadable:
        raise ValueError(session_records.registry_unreadable_reason(registry.unreadable))
    named: list[tuple[str, tuple[int, ...]]] = [
        (row["sessionId"], (row["pid"],)) for row in registry.records
        if member is not None and row["sessionId"] == member.current_session]
    if member is not None:
        codex = herdr.codex_conversations()
        if member.current_session in codex.live:
            named.append((member.current_session, codex.live[member.current_session]))
    for daemon in codex_daemon.read_daemons(os.environ):
        if isinstance(daemon.sessions, codex_daemon.DaemonUnreadable):
            raise ValueError(f"producer thread registry is unreadable: {daemon.sessions.reason}")
        named.extend((row.thread_id, ()) for row in daemon.sessions
                     if (member := membership.by_current_session(row.thread_id)) is not None
                     and base_kind(member.kind) == "producer" and member.name == name)
    for identity, pids in named:
        places = [pane["pane_id"] for pane in panes if pane["session_id"] == identity]
        if not places:
            for pid in pids:
                place = pane_reader.herdr_place_of(pid)
                if isinstance(place, herdr.HerdrPlace):
                    places.append(place.pane if place.session == client.session else f"{place.session}:{place.pane}")
                elif isinstance(place, pane_reader.UnprovedHerdrPlacement):
                    places.append(f"placement unknown for pid {pid}")
        conflicts.append((identity, ",".join(places) or "outside herdr"))
    locations: dict[str, set[str]] = {}
    unresolved: list[tuple[str, str]] = []
    for identity, pane in conflicts:
        if identity == "unidentified":
            unresolved.append((identity, pane))
        else:
            locations.setdefault(identity, set()).update(pane.split(","))
    for identity, panes_for_session in locations.items():
        panes_for_session.discard("outside herdr")
        unresolved.append((identity, ",".join(sorted(panes_for_session)) or "outside herdr"))
    return sorted(set(unresolved))


def producer_adoption_launch(identity: str, pane: str, client: herdr.Herdr) -> pane_launch.CurrentLaunch:
    """Prove a named native conversation before staff admission."""
    pane = pane.removeprefix(client.session + ":")
    if any(row["pane_id"] == pane for row in client.panes()):
        info = pane_reader.json_object(client.result("pane", "process-info", "--pane", pane).get("process_info"),
                                 "producer adoption process info")
        owner = pane_reader.foreground_pane_owner(info)
        if isinstance(owner, pane_reader.UnprovedForegroundOwner):
            raise ValueError(f"producer has no unique native foreground process: {owner.reason}")
        if isinstance(owner, pane_reader.NoForegroundAgent):
            raise ValueError("producer has no unique native foreground process")
        entry = client.producer_admission_launch(pane, owner.kind)
        if entry["session_id"] != identity:
            raise ValueError("producer pane runs another conversation")
        return entry
    from scripts.message import codex_daemon

    observed = herdr.read_conversation(identity)
    if isinstance(observed, herdr.LiveConversation) and len(observed.pids) > 1:
        raise ValueError("producer conversation has several native processes")
    if isinstance(observed, herdr.LiveConversation) and len(observed.pids) == 1:
        pid = observed.pids[0]
        native = pane_reader.native_process(pid, observed.kind)
        if native.current_identity != identity:
            raise ValueError("producer process runs another conversation")
        if observed.kind == "claude":
            registry = session_records.enumerate_running_sessions()
            if isinstance(registry, session_records.RunningSessionDiscoveryFailed):
                raise ValueError(registry.reason)
            if registry.unreadable:
                raise ValueError(session_records.registry_unreadable_reason(registry.unreadable))
            records = [row for row in registry.records if row["sessionId"] == identity]
            if len(records) != 1 or records[0]["pid"] != pid:
                raise ValueError("producer registry has no unique native process")
            folder = records[0].get("cwd", "")
        else:
            saved = _unrecorded_codex_launch(identity)
            if isinstance(saved, SessionNotFound):
                raise ValueError("producer thread folder is unavailable")
            folder = pane_record.resume_launch(saved)["cwd"]
        if not Path(folder).is_absolute():
            raise ValueError("producer folder is unavailable")
        entry = pane_record.launch("", identity, folder, native.environment, [observed.kind], kind=observed.kind)
        key = "CLAUDE_CONFIG_DIR" if observed.kind == "claude" else "CODEX_HOME"
        entry["config_dir"] = native.environment.get(key) or str(Path.home() / (".claude" if observed.kind == "claude" else ".codex"))
        entry.update(pid=pid, proc_start=native.started)
        place = pane_reader.herdr_place_of(pid)
        if isinstance(place, herdr.HerdrPlace):
            herdr.forget_pane_evidence(place.session, place.pane)
        if pane_reader.native_process(pid, observed.kind) != native:
            raise ValueError("producer process changed before adoption")
        return entry
    for daemon in codex_daemon.read_daemons(os.environ):
        if isinstance(daemon.sessions, codex_daemon.DaemonUnreadable):
            raise ValueError(daemon.sessions.reason)
        for thread in daemon.sessions:
            if thread.thread_id == identity and Path(thread.cwd).is_absolute():
                command = member_launch.codex_command(codex_home=daemon.owner.home)
                entry = pane_record.launch("", identity, thread.cwd, command.environment, command.argv, kind="codex")
                entry["config_dir"] = str(daemon.owner.home)
                return entry
    raise ValueError("producer has no proved live native conversation")


def producer_conversation_profile(client: herdr.Herdr, entry: pane_launch.CurrentLaunch
                                  ) -> tuple[models_registry.LaunchSettings, Path]:
    """Read the current profile of the producer conversation."""
    from scripts.agents import restart

    pane, identity = entry["pane_id"], entry["session_id"]
    kind = pane_launch.saved_kind(entry)
    process = client.foreground_launch(pane, kind)
    if (process.pid != entry.get("pid") or process.process.current_identity != identity
            or process.process.started != entry.get("proc_start")):
        raise ValueError("producer process changed before admission")
    variable = "CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"
    home = restart.process_account_home(process.process.environment, variable, kind)
    if kind == "claude":
        shown = restart.claude_pane_profile(client, pane, client.command_terminal(pane), identity)
        model = shown.model
        effort = shown.effort
    else:
        started = accounts.session_started_at(process.pid, process.process.started)
        if not isinstance(started, datetime):
            raise ValueError(f"{pane}: cannot read the Codex start time")
        with accounts.live_codex_profile(home, identity, started, retry_rollout=True) as current:
            if isinstance(current, accounts.CodexBeforeFirstTurn):
                model, effort = pane_record.codex_profile_arguments(process.arguments)
                if not model or not effort:
                    raise ValueError(f"{pane}: send one message in the session first. Then repeat the command.")
            elif isinstance(current, accounts.ObservedSessionModel):
                model, effort = current.model, current.effort
            else:
                raise ValueError(f"{pane}: cannot read the Codex model and effort")
    if not model:
        raise ValueError(f"{pane}: cannot read the Claude model")
    return models_registry.LaunchSettings(kind, model, effort, ""), home


def verify_producer_conversation(client: herdr.Herdr, entry: pane_launch.CurrentLaunch,
                                 settings: models_registry.LaunchSettings, home: Path) -> None:
    current, actual_home = producer_conversation_profile(client, entry)
    if actual_home.resolve() != home.resolve():
        raise ValueError("the native process uses another account home")
    from scripts.agents import restart

    wanted = restart.claude_account_version(settings.model, home) if settings.kind == "claude" else settings.model
    if current.kind != settings.kind or current.model != wanted or (settings.effort and current.effort != settings.effort):
        raise ValueError(f"the conversation uses {current.kind}:{current.model}:{current.effort}. "
                         + f"Expected {settings.kind}:{settings.model}:{settings.effort}.")


def _verify_producer_launch_profile(client: herdr.Herdr, entry: pane_launch.CurrentLaunch,
                                       settings: models_registry.LaunchSettings, home: Path,
                                       configuration: models_registry.LaunchModelConfiguration) -> None:
    """Check the native process against the selected producer profile."""
    native = client.foreground_launch(entry["pane_id"], settings.kind)
    if (native.pid != entry.get("pid") or native.process.current_identity != entry["session_id"]
            or native.process.started != entry.get("proc_start")):
        raise ValueError("producer process changed before admission")
    pane_record.verify_native_profile(settings, native.arguments,
                                      configuration.environment(native.process.environment), home)


def _producer_adoption_home(entry: pane_launch.CurrentLaunch) -> staff.SessionHome:
    home = pane_launch.config_home(entry, record=staff.StaffSnapshot(()))
    if not isinstance(home, staff.SessionHome):
        raise ValueError("producer account is unavailable")
    return home


def prove_producer_adoption(identity: str, pane: str, client: herdr.Herdr, settings: models_registry.LaunchSettings,
                            configured_home: Path) -> tuple[pane_launch.CurrentLaunch, staff.SessionHome]:
    """Check the live producer before the first cast write."""
    entry = producer_adoption_launch(identity, pane, client)
    home = _producer_adoption_home(entry)
    if not entry["pane_id"] or pane_launch.agent_kind(entry) != settings.kind or home.path.resolve() != configured_home.resolve():
        raise ValueError("the live producer differs from the selected pane, backend or account")
    verify_producer_conversation(client, entry, settings, configured_home)
    return entry, home


def adopt_named_producer(request: ProducerFirstStart, identity: str, pane: str, client: herdr.Herdr, *,
                         settings: models_registry.LaunchSettings, configured_home: Path,
                         configuration: models_registry.LaunchModelConfiguration,
                         profile_check: pane_launch.ProducerProfileCheck = pane_launch.ProducerProfileCheck.LAUNCH_ARGUMENTS,
                         source_owner: StaffRow | None = None, recover_committed: bool = False,
                         member: StaffRow | SessionWithoutStaffRow = SESSION_WITHOUT_STAFF_ROW) -> ClaudeUp:
    """Admit one proved live conversation without a launch."""
    try:
        entry = producer_adoption_launch(identity, pane, client)
        native = staff.native_id(entry["session_id"])
        home = _producer_adoption_home(entry)
        folder = Path(entry["cwd"])
        kind = pane_launch.agent_kind(entry)
        with build_folders.hold_checkout_publication(folder):
            entry["name"] = request.name
            machine = remote.local_machine()
            member_kind = member.kind if isinstance(member, staff.StaffRow) else staff.admission_kind("producer", request.name)
            bound = models_registry.producer_profile_is_bound(request.name, configuration)
            producer_start: staff.NativeOwnerStart | Literal["probe"] = "probe"
            if bound:
                if not entry["pane_id"] or kind != settings.kind or home.path.resolve() != configured_home.resolve():
                    raise ValueError("the live producer differs from the selected pane, backend or account")
                if profile_check is pane_launch.ProducerProfileCheck.LIVE_ADOPTION:
                    verify_producer_conversation(client, entry, settings, configured_home)
                else:
                    _verify_producer_launch_profile(client, entry, settings, configured_home, configuration)
                producer_start = staff.NativeOwnerStart(kind, machine, datetime.fromisoformat(entry["written_at"]))
            elif entry["pane_id"]:
                pane_record.write(client.session, entry)
            clone = (isinstance(member, staff.StaffRow) and is_test_kind(member.kind)
                     and isinstance(member.clone_of, staff.ProducerClone))
            row = staff.ensure(member_kind, name=request.name, runtime_id=native,
                worktree=staff.PresentWorktree(machine, folder),
                doc=staff.DOC_UNFILLED if clone else staff.LiveDoc(machine, request.folder),
                producer_start=producer_start, expected_owner=source_owner, recover_committed=recover_committed)
            if row.home != home:
                row = staff.set_home(row.id, home)
            if entry["pane_id"]:
                expectation = (pane_record.producer_launch_request(row, native, folder, configured_home, settings, configuration)
                               if bound else pane_launch.ProducerLaunchRequest(row.id, native, kind, folder, home.path))
                if profile_check is pane_launch.ProducerProfileCheck.LIVE_ADOPTION:
                    expectation = replace(expectation, profile_check=profile_check)
                with pane_launch.producer_launch_request(expectation):
                    if bound:
                        with pane_launch.producer_publication_configuration(configuration):
                            pane_record.write(client.session, entry)
                    else:
                        row = pane_launch.staff_admitted(row)
                if bound:
                    publication = pane_record.read_strict(client.session).get(entry["pane_id"])
                    if (publication is None or publication.get("staff_id") != row.id
                            or not publication.get("producer_binding", False)
                            or publication.get("profile_revision", "") != expectation.revision):
                        raise ValueError("producer adoption needs pane publication; retain its native conversation")
                client.remember_row_tab(str(row.id), entry["pane_id"])
            _producer_admission_path(request.name).unlink(missing_ok=True)
            label = accounts.claude_config_label(home.path) if kind == "claude" else agent_accounts.codex_home_role_label(home.path)
            return ClaudeUp(str(row.current_session), entry["pane_id"], label, start_state=ClaudeStartState.ALREADY_RUNNING)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        raise ValueError(f"session {identity}, pane {pane}: producer adoption is unproved: {error}") from error


def _locked_first_producer_resume(request: ProducerFirstStart, *, to: str, why: str = "resumed by name", requester: str = "",
                                  resend_opening: bool = False,
                                  client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW) -> ResumeResult:
    """Serialize producer admission and replacement."""
    path = _producer_admission_path(request.name)
    with staff.slot_operation("producer-first-" + request.name, request.name):
        try:
            saved = producer_creation.read_record(producer_creation.record_path(request.name))
            marker = producer_creation.require_record(request.name, saved)
            opening = _pending_producer_opening(request.name, saved)
        except (OSError, ValueError, staff.StaffRefused) as error:
            return ResumeFailed(request.name, str(error))
        if isinstance(opening, PendingProducerOpening):
            if marker is None:
                return ResumeFailed(request.name, f"creation has no shared marker. Run {producer_creation.retry(request.name)}.")
            request = replace(request, folder=opening.folder)
        if resend_opening and (not isinstance(opening, PendingProducerOpening) or not path.is_file()):
            return ResumeFailed(request.name, "there is no reserved pane with a pending opening prompt")
        record = staff.initial_snapshot()
        row = next((row for row in record.rows if base_kind(row.kind) == "producer" and row.name == request.name), None)
        if row is None:
            return _first_producer_resume(request, to=to, client=client,
                                          opening=opening, marker=marker, resend_opening=resend_opening)
        if not path.exists() and isinstance(opening, herdr.NoOpeningPrompt):
            with staff.row_operation(str(row.id)):
                return _resume(str(row.id), to=to, why=why, requester=requester, client=client)
        return _first_producer_resume(request, to=to, client=client, member=row,
                                      opening=opening, marker=marker, resend_opening=resend_opening)


@final
@dataclass(frozen=True)
class UnprovedCodexRollout(herdr.TranscriptUnreadable):
    reason: str
    malformed: bool = False


@final
@dataclass
class CodexProducerPromptCursor(herdr.TranscriptCursor):
    """Read Codex user turns for the opening prompt check."""

    _malformed: UnprovedCodexRollout | None = field(default=None, init=False)

    @override
    def allows_resend(self) -> bool:
        return isinstance(self.readability, UnprovedCodexRollout) and self.readability.malformed

    @override
    def read_turns(self) -> list[tuple[datetime, dict[str, object]]]:
        from scripts.production import worker_admission

        self.readability = self._malformed or herdr.TranscriptReadable()
        try:
            source = worker_admission.codex_transcript_source(self.transcript.session_id, self.transcript.config_dir)
        except ValueError:
            return []
        except OSError:
            self.readability = herdr.TranscriptUnreadable()
            return []
        try:
            with open_transcript(source) as stream:
                size = stream.seek(0, os.SEEK_END)
                offset = self.offsets.get(source, 0)
                if size < self.sizes.get(source, 0):
                    offset = 0
                    _ = self.turns.pop(source, None)
                self.sizes[source] = size
                self.offsets[source] = offset
                turns = self.turns.setdefault(source, [])
                _ = stream.seek(offset)
                while line := stream.readline():
                    if not line.endswith(b"\n"):
                        self.readability = UnprovedCodexRollout("the first turn is still being written")
                        break
                    self.offsets[source] = stream.tell()
                    try:
                        value = cast(object, json.loads(line))
                        if not isinstance(value, dict):
                            continue
                        row = cast(dict[str, object], value)
                    except ValueError:
                        self._malformed = UnprovedCodexRollout(
                            "a malformed Codex rollout line may contain the opening prompt", malformed=True)
                        self.readability = self._malformed
                        continue
                    stamp = row.get("timestamp")
                    try:
                        at = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None
                    except ValueError:
                        at = None
                    if at is not None and at.tzinfo is not None and at <= self.since:
                        continue
                    role, _, text = worker_admission.transcript_entry(row, set()).partition("\n")
                    if role == "user:":
                        turns.append((at if at is not None and at.tzinfo is not None else self.since,
                                      {"type": "user", "content": text, "isMeta": row.get("isMeta", False)}))
                return turns
        except (OSError, ValueError, subprocess.SubprocessError):
            self.readability = herdr.TranscriptUnreadable()
            return []


def _confirm_producer_opening(request: ProducerFirstStart, opening: PendingProducerOpening,
                              pending: PendingProducerAdmission, identity: str, client: herdr.Herdr, *,
                              resend: bool) -> None:
    if isinstance(pending.opening, ProducerOpeningUnconfirmed):
        transcript = herdr.SessionTranscript(pending.home, identity)
        cursor_type = CodexProducerPromptCursor if pending.kind == "codex" else herdr.TranscriptCursor
        cursor = cursor_type(transcript, opening.since)
        command = command_for_family("/producer:produce", pending.kind)
        text = f"Read ~/rust/hanadocs/{request.name}/README.md, then run {command}."

        def reason(state: UnprovedCodexRollout) -> str:
            if state.malformed:
                recovery = producer_creation.recovery_command("resume", request.name, "--resend-opening-prompt")
                return f"{state.reason}. Check the pane, then run {recovery} if the prompt is absent."
            return state.reason

        proof = cursor.submitted_prompt(script_prompt(text))
        if not isinstance(proof, herdr.PromptSubmitted):
            if resend and not cursor.allows_resend():
                raise ValueError("a resend requires a malformed Codex rollout line")
            if not resend and isinstance(cursor.readability, UnprovedCodexRollout):
                raise OSError(reason(cursor.readability))
            proof = _submit_fresh_opening(client, pending.pane, herdr.OpeningPrompt(
                text, transcript, cursor=cursor, resend_once=resend), opening.since,
                f"opening prompt of producer {request.name}: not confirmed")
            if isinstance(proof, herdr.PromptNotSubmitted):
                state = cursor.readability
                raise OSError(reason(state) if isinstance(state, UnprovedCodexRollout) and not resend else proof.reason)
        _write_producer_reservation(request, replace(pending, opening=ConfirmedProducerOpening(identity)))
    opening.confirm(identity)


def _check_producer_admission_account(pending: PendingProducerAdmission, to: str) -> None:
    if to:
        selected = member_account.producer_account(pending.kind, to=to)
        requested_home = selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home
        if requested_home.resolve() != pending.home.resolve():
            raise ValueError("pending producer admission uses another account; complete its admission before an account move")


def _first_producer_resume(request: ProducerFirstStart, *, opening: PendingProducerOpening | herdr.NoOpeningPrompt, to: str,
                           marker: producer_creation.Marker | None, resend_opening: bool,
                           client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW,
                           member: StaffRow | SessionWithoutStaffRow = SESSION_WITHOUT_STAFF_ROW) -> ResumeResult:
    """Retain the pane before launch and admit only its proved native identity."""
    began = monotonic()
    admission = ExitStack()
    try:
        member_kind = member.kind if isinstance(member, staff.StaffRow) else staff.admission_kind("producer", request.name)
        test_role = is_test_kind(member_kind)
        clone = (test_role and isinstance(member, staff.StaffRow)
                 and isinstance(member.clone_of, staff.ProducerClone))
        if not clone and not (request.folder / "README.md").is_file():
            if marker is not None:
                raise ValueError(f"producer README is unavailable. Run {producer_creation.retry(request.name)}.")
            raise ValueError(f"producer README is unavailable: {request.folder / 'README.md'}")
        starter = cast(RowStarter, cast(object, import_module("scripts.agents.restart")))
        configuration = models_registry.launch_snapshot()
        configured = (member_launch.configured_launch(member.id, configuration=configuration)
                      if isinstance(member, staff.StaffRow)
                      else member_launch.producer_launch(request.name, kind=member_kind, configuration=configuration))
        settings = models_registry.LaunchSettings(
            configured.account.tool, configured.model, configured.effort, configured.service_tier)
        kind = settings.kind
        selected = accounts.configured_launch_account(configured)
        configured_home = selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home
        client = herdr.Herdr(herdr.shared_session()) if isinstance(client, herdr.LaunchClientSource) else client
        path = _producer_admission_path(request.name)
        recovering_admission = path.exists()
        source_owner = member if (test_role and isinstance(member, staff.StaffRow)
                                  and isinstance(member.ownership, staff.RecordedOwnership)) else None
        conflicts = producer_conflicts(request.name, client)
        checkouts = [request.folder]
        if isinstance(member, staff.StaffRow) and isinstance(member.worktree, staff.PresentWorktree):
            checkouts.append(member.worktree.path)
        if len(conflicts) == 1:
            identity, pane = conflicts[0]
            observed = producer_adoption_launch(identity, pane, client)
            checkouts.append(Path(observed["cwd"]))
        _ = admission.enter_context(build_folders.hold_checkout_publication(*checkouts))
        if isinstance(member, staff.StaffRow):
            _ = admission.enter_context(staff.row_operation(member.id))
            current = staff.authority_snapshot().by_id(member.id)
            if (current is None or current.kind != member.kind or current.name != member.name
                    or current.worktree != member.worktree or current.current_session != member.current_session):
                raise ValueError("the producer changed before admission")
        if len(conflicts) > 1:
            raise ValueError("producer sessions conflict: " + "; ".join(
                f"session {identity}, pane {pane}" for identity, pane in conflicts))
        if recovering_admission:
            saved = pane_reader.json_object(cast(object, json.loads(path.read_text(encoding="utf-8"))), "pending producer admission")
            if saved.get("kind") != kind or saved.get("folder") != str(request.folder):
                raise ValueError("pending producer settings differ; retain its pane and inspect the admission record")
            confirmed = saved.get("opening_confirmed")
            pending = PendingProducerAdmission(pane_reader.json_text(saved.get("pane"), "producer pane"),
                pane_reader.json_text(saved.get("terminal"), "producer terminal"), kind,
                Path(pane_reader.json_text(saved.get("home"), "producer account")),
                ConfirmedProducerOpening(confirmed) if isinstance(confirmed, str) else ProducerOpeningUnconfirmed(),
                source_owner=staff.StaffRow.from_json(saved["source_owner"]) if "source_owner" in saved else None)
            _check_producer_admission_account(pending, to)
            if conflicts:
                retained = pane_record.read_strict(client.session).get(pending.pane)
                if isinstance(opening, PendingProducerOpening) or isinstance(pending.opening, ConfirmedProducerOpening):
                    if conflicts[0][1] != pending.pane:
                        raise ValueError("the live producer is outside its reserved pane")
                elif retained is None or pane_record.resume_launch(retained)["session_id"] != conflicts[0][0]:
                    return adopt_named_producer(request, *conflicts[0], client, source_owner=pending.source_owner,
                                                recover_committed=True, member=member, settings=settings,
                                                configured_home=configured_home, configuration=configuration)
        elif conflicts:
            identity, pane = conflicts[0]
            if isinstance(opening, herdr.NoOpeningPrompt):
                return adopt_named_producer(request, identity, pane, client, source_owner=source_owner, member=member,
                                            settings=settings, configured_home=configured_home, configuration=configuration)
            if not isinstance(member, staff.StaffRow) or identity != member.current_session:
                raise ValueError(f"another live producer session remains: {identity}, pane {pane}")
            entry = producer_adoption_launch(identity, pane, client)
            home = pane_launch.config_home(entry, record=staff.StaffSnapshot(()))
            pane_row = client.pane_row(pane)
            if not isinstance(home, staff.SessionHome) or isinstance(pane_row, pane_reader.NoPane):
                raise ValueError("cannot find the admitted producer's pane and account")
            pending = PendingProducerAdmission(pane, pane_reader.json_text(pane_row.get("terminal_id"), "producer terminal"),
                                              kind, home.path, source_owner=source_owner)
            _check_producer_admission_account(pending, to)
            _write_producer_reservation(request, pending)
        else:
            pending = replace(_reserve_producer_pane(request, kind, configured_home, client, configuration),
                              source_owner=source_owner)
            _save_producer_reservation(request, pending, client)
        pane_row = client.pane_row(pending.pane)
        if isinstance(pane_row, pane_reader.NoPane) or pane_row.get("terminal_id") != pending.terminal:
            if resend_opening:
                raise ValueError("the reserved pane changed. Run agents resume without the resend option.")
            lost = pending
            retained = pane_record.read_strict(client.session).get(lost.pane)
            if retained is not None and not isinstance(herdr.read_conversation(pane_record.resume_launch(retained)["session_id"], kind), herdr.StoppedConversation):
                raise ValueError("retained producer conversation is not proved stopped; retain its admission record")
            pending = _reserve_producer_pane(request, kind, lost.home, client, configuration)
            pending = replace(pending, opening=lost.opening, source_owner=lost.source_owner)
            if retained is not None:
                replacement = retained.copy()
                replacement["pane_id"] = pending.pane
                _ = replacement.pop("pid", None)
                _ = replacement.pop("proc_start", None)
                with pane_launch.locked(pane_record.record_path(client.session)):
                    entries = pane_record.read_strict(client.session)
                    current = entries.get(pending.pane)
                    if (current is not None and pane_record.resume_launch(current)["session_id"]
                            != pane_record.resume_launch(retained)["session_id"]):
                        raise ValueError("replacement producer pane holds another conversation; retain its launch record")
                    entries[pending.pane] = replacement
                    pane_launch.save(pane_record.record_path(client.session), entries)
            _save_producer_reservation(request, pending, client)
            if retained is not None:
                pane_launch.retire_launch(pane_record.record_path(client.session), lost.pane, retained)
        starting = isinstance(client.pane_activity(pending.pane), herdr.PaneAtShell)
        if resend_opening and starting:
            raise ValueError("the reserved pane is at a shell. Run agents resume without the resend option.")
        if starting:
            if pending.home.resolve() != configured_home.resolve():
                pending = replace(pending, home=configured_home)
                _write_producer_reservation(request, pending)
            retained = pane_record.read_strict(client.session).get(pending.pane)
            if retained is not None:
                arguments = pane_record.configured_resume_arguments(retained, pane_record.resume_launch(retained)["session_id"], request.name,
                    settings, configuration=configuration)
                live = herdr.read_conversation(pane_record.resume_launch(retained)["session_id"], kind)
                if not isinstance(live, herdr.StoppedConversation):
                    raise ValueError("retained producer conversation is not proved stopped; retain its admission record")
            else:
                arguments = starter.producer_arguments(request.name, settings, configuration)
                if isinstance(member, staff.StaffRow) and isinstance(opening, PendingProducerOpening):
                    if kind == "codex":
                        arguments = member_launch.codex_command(arguments, operation="resume",
                            identity=member.current_session).arguments
                    else:
                        arguments[:0] = ["--resume", str(member.current_session)]
                    if not isinstance(herdr.read_conversation(member.current_session, kind), herdr.StoppedConversation):
                        raise ValueError("the admitted producer conversation is not proved stopped")
            shell_setup = ":"
            if recovering_admission:
                selected_environment = accounts.configured_launch_environment(configured)
                exports = shlex.join([f"{key}={value}" for key, value in selected_environment.items()])
                shell_setup = f"export {exports}"
            if kind == "claude":
                accounts.check_claude_launch_credit(pending.home, datetime.now(timezone.utc))
                arguments = models_registry.claude_arguments(arguments,
                    configuration.environment(herdr.agent_base_environment(
                        account_reader.named_account_environment(pending.home), herdr.NO_ENVIRONMENT_REMOVALS)))
            command = herdr.AgentLaunchCommand(["eval", herdr.agent_alias_script(kind, {}) + shell_setup])
            client.run_in_pane(pending.pane, command, terminal=pending.terminal)
            folder_member = (session_folder.Member(str(member.id), member.name) if isinstance(member, staff.StaffRow)
                             else session_folder.FolderOwner.UNSTAFFED)
            start_seconds = conf.read("shutdown").number("start_seconds")
            started_at = monotonic()
            work = f"first start of producer {request.name}: {kind} start not confirmed"
            try:
                if kind == "codex":
                    arguments = member_launch.codex_command(arguments, trust_folder=request.folder).arguments
                outcome = herdr.start_agent(client.session, pending.pane, kind,
                    arguments, herdr.NoOpeningPrompt(),
                    int(start_seconds * 1000), agent=request.name,
                    claude_pane=herdr.ClaudePaneLaunch(folder_member, pending.terminal))
            except Exception:
                _record_start_spent(start_seconds, start_seconds, started_at, work)
                raise
            if isinstance(outcome, herdr.PromptNotSubmitted):
                _record_start_spent(start_seconds, start_seconds, started_at, work)
                raise OSError(outcome.reason)
        entry = client.producer_admission_launch(pending.pane, kind)
        home = pane_launch.config_home(entry, record=staff.StaffSnapshot(()))
        if (not isinstance(home, staff.SessionHome) or home.path.resolve() != pending.home.resolve()
                or Path(entry["cwd"]).resolve() != request.folder.resolve()):
            raise ValueError("producer process differs from its reserved folder or account")
        identity = staff.native_id(entry["session_id"])
        if models_registry.producer_profile_is_bound(request.name, configuration):
            _verify_producer_launch_profile(client, entry, settings, pending.home, configuration)
        if isinstance(pending.opening, ConfirmedProducerOpening) and identity != pending.opening.identity:
            raise ValueError("the opening prompt was confirmed for another conversation")
        if (isinstance(opening, PendingProducerOpening) and isinstance(member, staff.StaffRow)
                and identity != member.current_session):
            raise ValueError("the opening prompt belongs to another conversation")
        entry["name"] = request.name
        pane_record.write(client.session, entry)
        if isinstance(opening, PendingProducerOpening):
            _confirm_producer_opening(request, opening, pending, identity, client, resend=resend_opening)
        folder = staff.PresentWorktree(remote.local_machine(), request.folder)
        document: staff.LiveDoc | staff.WrappedDoc | staff.DocUnfilled = (
            staff.DOC_UNFILLED if clone else staff.LiveDoc(folder.machine, request.folder))
        if isinstance(member, staff.StaffRow):
            if isinstance(member.worktree, staff.PresentWorktree):
                folder = member.worktree
            if not isinstance(member.doc, staff.DocUnfilled):
                document = member.doc
        row = staff.ensure(member_kind, name=request.name, runtime_id=identity, worktree=folder, doc=document,
                           expected_owner=pending.source_owner, recover_committed=recovering_admission)
        expectation = pane_record.producer_launch_request(row, identity, request.folder, pending.home, settings, configuration)
        with (pane_launch.producer_launch_request(expectation),
              pane_launch.producer_publication_configuration(configuration)):
            row = pane_launch.staff_admitted(row)
        publication = pane_record.read_strict(client.session).get(pending.pane)
        if publication is None or not publication.get("producer_binding", False):
            raise ValueError("producer admission needs pane publication; retain its native conversation")
        client.remember_row_tab(str(row.id), pending.pane)
        if marker is not None:
            producer_creation.finish(request.name, marker)
        path.unlink(missing_ok=True)
        label = (accounts.claude_config_label(pending.home) if kind == "claude"
                 else agent_accounts.codex_home_role_label(pending.home))
        return ClaudeUp(str(row.current_session), pending.pane, label,
                        elapsed_seconds=monotonic() - began, start_state=ClaudeStartState.STARTED)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return ResumeFailed(request.name, str(error))
    finally:
        admission.close()


@dataclass(frozen=True)
class ProducerFamilyUnavailable:
    """The observed session and its saved binding do not supply a family."""


def _producer_current_kind(row: StaffRow, entry: pane_record.PaneLaunch | None
                           ) -> Literal["claude", "codex"] | ProducerFamilyUnavailable:
    try:
        return pane_launch.current_kind(row)
    except ValueError:
        if entry is None or not entry.get("producer_binding", False):
            return ProducerFamilyUnavailable()
        return launch_records.launched_kind(entry)



_UNREAD_NAMES = LaunchNamesNotRead()
_resume_names: ContextVar[LaunchNames | LaunchNamesNotRead] = ContextVar("resume_names", default=_UNREAD_NAMES)
_NO_SOURCE_ACCOUNTS: Mapping[str, str] = MappingProxyType({})
_detached_moves: ContextVar[bool] = ContextVar("detached_moves", default=False)
_MOVE_RETRY_REASON = "retry account move"


class ResumeOutsideMove:
    """This resume has no move confirmation."""


class ResumeProcessUnproved:
    """The resume has no specific Claude process to check."""


_RESUME_PROCESS_UNPROVED = ResumeProcessUnproved()


@dataclass
class MoveResume:
    source_account: str
    process: sessions.LiveSessionProcess | ResumeProcessUnproved = _RESUME_PROCESS_UNPROVED
    checked_takeover: bool = False
    defer_worker_restore: bool = False
    group_claim: moves.MemberMoveClaim | moves.NoAdmittedMemberMove = moves.NoAdmittedMemberMove.NONE
    attempt: MoveStopAttempt | None = None
    independent_unit: bool = False

    def account_notice(self, destination: str) -> AccountMove | NoAccountMove:
        if self.source_account and destination and self.source_account != destination:
            return AccountMove(self.source_account, destination)
        return NO_ACCOUNT_MOVE


def check_group_resume_owner() -> None:
    move = _move_resume.get()
    if isinstance(move, MoveResume) and isinstance(claim := move.group_claim, moves.MemberMoveClaim):
        driver = claim.request.driver
        if isinstance(driver, moves.NativeGroupMove) and moves.read_member_move_claims(staff.StaffId(driver.reference)).admitted != claim:
            raise moves.GroupAdmissionClosed("The group move no longer owns this request.")


@dataclass(frozen=True)
class PauseMovePromptRefused(ResumeFailed):
    """The session started, and Herdr refused the pause prompt."""


def _submit_pause_move_prompt(client: herdr.Herdr, running: ClaudeUp, message: str) -> ClaudeUp | PauseMovePromptRefused:
    try:
        client.prompt(running.pane_id, message, target=running.session_id)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return PauseMovePromptRefused(running.session_id, str(error))
    return running


@dataclass(frozen=True)
class MoveTargetNotReached(StopFailed):
    """The director runs on another account after the takeover check."""

    account: str


class ReportMoveFailureNow:
    """Report the failure without waiting for a move lock."""


@dataclass(frozen=True)
class DeferredUnitMoveFailure:
    """Report this unit's failure after the move releases its row lock."""

    name: str


_move_resume: ContextVar[MoveResume | ResumeOutsideMove] = ContextVar("move_resume", default=ResumeOutsideMove())
_REPORT_MOVE_FAILURE_NOW = ReportMoveFailureNow()
_move_failure_reporting: ContextVar[ReportMoveFailureNow | DeferredUnitMoveFailure] = ContextVar(
    "move_failure_reporting", default=_REPORT_MOVE_FAILURE_NOW)
# A user command checks a held row again after this time. A poll is necessary: flock has no timeout, and the
# wait also watches the restart activity lock.
_ROW_POLL_SECONDS = 0.2


@dataclass(frozen=True)
class ResolvedMoveMember:
    owner: pane_launch.StaffLaunchReference | pane_launch.NativeLaunchReference
    name: str
    test_member: bool = False

    @property
    def reference(self) -> str:
        return self.owner.id if isinstance(self.owner, pane_launch.StaffLaunchReference) else self.owner.session

    @property
    def row_key(self) -> str:
        return self.owner.id if isinstance(self.owner, pane_launch.StaffLaunchReference) else moves.native_row_key(self.owner.session)

    def staff_row(self, record: StaffSnapshot) -> StaffRow | None:
        return record.by_id(self.owner.id) if isinstance(self.owner, pane_launch.StaffLaunchReference) else None


@dataclass
class LockedMoveRow:
    session: str
    member: ResolvedMoveMember
    identity: str
    lock: ExitStack
    marked_target: str = ""
    took_group_claim: bool = False


@dataclass(frozen=True)
class PreparedMovePane:
    tab: herdr.TabSession
    publication: pane_launch.LaunchPublication


@dataclass(frozen=True)
class LiveMoveSource:
    """The process that supplied the source account for the move."""

    session: ClaudeUp
    pid: int
    started: str
    pane: PreparedMovePane | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class StoppedMoveSource:
    """The source read found no live process."""


@dataclass(frozen=True)
class MoveStopTarget:
    """The locked row identifies the conversation the stop may act on."""

    member: ResolvedMoveMember
    identity: str
    source: LiveMoveSource | StoppedMoveSource


@dataclass(frozen=True)
class MoveRequestNotRecorded:
    """There is no journal request for this stop."""


class MoveRequestRefused(ValueError):
    """The stop cannot proceed because it could not record a request."""


@dataclass(frozen=True)
class PreparedMoveRequest:
    journal: moves.RequestedMove
    notice_source: str


class BaseMoveAdmission(Enum):
    BASE = "base"


@dataclass(frozen=True)
class ScheduledStop:
    settings: conf.ConfigRead
    signal_or_exit: Event


class UnscheduledStop(Enum):
    NONE = "none"


_NO_MOVE_ANSWER = "Claude did not answer the resume message."


@dataclass(frozen=True)
class MoveTurn:
    cursor: herdr.TranscriptCursor
    live: sessions.LiveSessionProcess
    submitted_at: float

    def answered_or_compacting(self) -> bool:
        if compaction_marker.claude_compaction_started_after(self.cursor.transcript.session_id, self.cursor.since):
            return True
        for _, row in self.cursor.read_turns():
            if row.get("type") != "assistant" or row.get("isApiErrorMessage") is True:
                continue
            message = row.get("message")
            if isinstance(message, dict):
                model = cast(dict[str, object], message).get("model")
                if isinstance(model, str) and model and model != "<synthetic>":
                    return True
        return False

    def for_session(self, identity: str) -> MoveTurn:
        """Read the copied session when the move continued in a copy."""
        transcript = self.cursor.transcript
        if identity == transcript.session_id:
            return self
        copied = herdr.SessionTranscript(transcript.config_dir, identity)
        return replace(self, cursor=herdr.TranscriptCursor(copied, self.cursor.since))

    def observe(self, result: ClaudeUp, deadline: float, requester: str, why: str) -> str:
        live = self.live
        turn = self.for_session(result.session_id)
        try:
            generation = live.started if isinstance(live.started, str) else session_records.process_start_before(
                live.pid, deadline)
            if monotonic() >= deadline:
                return _NO_MOVE_ANSWER
            if not generation:
                return "Cannot verify the Claude process."
            with operation_deadline.within(deadline):
                return _check_stay(result.session_id, result.pane_id, result.account, live.pid, generation,
                                   requester, why, turn=turn)
        except TimeoutError:
            return _NO_MOVE_ANSWER
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            return str(error) or "Cannot verify the first Claude turn."


class MoveTurnPending(ResumePending):
    """The process alone cannot prove this move."""


class ExitNotConfirmed(Enum):
    PENDING = "no confirmed exit"


@dataclass(frozen=True)
class ConfirmedExit:
    tick: float
    step_seconds: float


@dataclass
class MoveStopAttempt:
    target: MoveStopTarget
    build_request: Callable[[], PreparedMoveRequest]
    request: PreparedMoveRequest | MoveRequestNotRecorded = field(default_factory=MoveRequestNotRecorded)
    group_intent: moves.SelectedGroupMove | None = None
    batch_id: str = ""
    fence: moves.GroupAdmissionFence | BaseMoveAdmission = BaseMoveAdmission.BASE
    remote_checked: bool = False
    workers_pool: bool = False
    claim: moves.MemberMoveClaim | moves.NoAdmittedMemberMove = moves.NoAdmittedMemberMove.NONE
    claim_renewals: ExitStack = field(default_factory=ExitStack)
    step_times: dict[moves.MoveStep, float] = field(default_factory=dict)
    triggered_at: float | None = None
    scheduled: ScheduledStop | UnscheduledStop = UnscheduledStop.NONE
    names: LaunchNames | None = None
    turn: MoveTurn | None = None
    opening: Callable[[], moves.MoveResumeMessage] | None = None
    # Reads the first answer while `opening` still delivers the resume message.
    opening_turn: MoveTurn | None = None
    resume_command: str = ""
    late_resume: moves.LateResume | None = None
    retry_command: str = ""
    launch_pane: str = ""
    command_at: datetime | None = None
    command_tick: float | None = None
    exit_time: ConfirmedExit | ExitNotConfirmed = ExitNotConfirmed.PENDING
    launched: sessions.LiveSessionProcess | None = None
    worker_reads: worker.MoveWorkerReads | None = None

    @contextmanager
    def admission(self) -> Generator[None]:
        if self.group_intent is None:
            yield
            return
        began = monotonic()

        def record_wait() -> None:
            self.step_times[moves.MoveStep.SIGNAL_LOCK_WAIT] = monotonic() - began

        if self.remote_checked:
            with moves.group_signal_fence(self.group_intent.group):
                record_wait()
                yield
        else:
            with accounts.group_member_admission(self.group_intent, self.batch_id, on_lock=record_wait):
                yield

    @cached_property
    def _prepared_request(self) -> PreparedMoveRequest:
        return self.build_request()

    def record_request(self) -> None:
        try:
            request = self._prepared_request
            moves.append_move(request.journal)
            self.request = request
        except Exception as error:
            raise MoveRequestRefused(f"could not record the move request: {error}") from error

    def record_admission(self, *, claim_locked: bool = False) -> None:
        if self.group_intent is None and isinstance(self.fence, BaseMoveAdmission):
            return
        target = self._prepared_request.journal["to"]
        if isinstance(target, str):
            if isinstance(self.fence, moves.GroupAdmissionFence):
                self.claim = moves.admit_group_member(self.fence, target, workers_pool=self.workers_pool)
                if isinstance(self.claim, moves.MemberMoveClaim):
                    member = staff.StaffId(self.fence.reference)
                    self.claim_renewals.enter_context(moves.keep_member_move_claim_fresh(member, self.claim))
                    return
            elif moves.save_group_member_admission(self.batch_id, self.target.member.reference, self.target.identity,
                                                   target, claim_locked=claim_locked):
                return
        raise MoveRequestRefused("the group move no longer owns this request")

    def finish_group_admission(self) -> bool:
        if isinstance(self.claim, moves.MemberMoveClaim):
            member = staff.StaffId(self.target.member.reference)
            if self.claim.authority_generation:
                with accounts.worker_moves_remote_checks():
                    if not moves.finish_authority_member_move(member, self.claim.request.operation,
                                                               self.claim.authority_generation):
                        return False
            return moves.finish_member_move(member, self.claim)
        return True


class StopTargetAtUse:
    """The stop must resolve its own target."""


_move_stop_target: ContextVar[MoveStopAttempt | StopTargetAtUse] = ContextVar(
    "move_stop_target", default=StopTargetAtUse())


@dataclass(frozen=True)
class DetachedMoveRequest:
    request_id: str
    staff_members: frozenset[str]


@dataclass(frozen=True)
class DetachedHandMoveRequest(DetachedMoveRequest):
    deadline: float


@dataclass(frozen=True)
class DetachedScheduledMove(DetachedMoveRequest):
    """The child owns the batch and claims each member when it can stop it."""

    triggered_at: float


class NewMoveRequest:
    """The caller requests a new account move."""


class LegacyMoveReport:
    """A legacy report supplies display data only."""


class NoMoveProgress:
    """The batch has no writable progress record."""


@dataclass
class MoveBatchProgress:
    record: moves.TrackedMove
    references: dict[str, str]

    def record_step(self, step: moves.MoveStep, seconds: float) -> None:
        progress = self.record.progress
        times = {**progress.step_times, step: progress.step_times.get(step, 0) + seconds}
        self.record = replace(self.record, progress=replace(progress, step_times=times))


@final
@dataclass
class MoveSourcePanes:
    membership: StaffSnapshot
    reads: pane_reader.MovePaneReads = field(default_factory=pane_reader.MovePaneReads)
    identities: pane_reader.RuntimeIdentities = field(default_factory=dict)

    @cached_property
    def client(self) -> herdr.Herdr:
        return herdr.Herdr(herdr.shared_session())

    @cached_property
    def panes(self) -> list[pane_reader.PaneIdentity]:
        return self.client.panes()

    @cached_property
    def reported(self) -> dict[str, list[pane_reader.PaneIdentity]]:
        by_session: dict[str, list[pane_reader.PaneIdentity]] = {}
        for pane in self.panes:
            if identity := pane["session_id"]:
                by_session.setdefault(identity, []).append(pane)
        return by_session

    def reported_panes(self, identity: str) -> Sequence[pane_reader.PaneIdentity]:
        return self.reported.get(identity) or ()

    @cached_property
    def publications(self) -> pane_launch.LaunchPublications:
        return pane_launch.LaunchPublications.read(pane_record.record_directory())

    @cached_property
    def entries(self) -> Mapping[str, pane_launch.PaneLaunch]:
        return self.publications.entries.get(pane_record.record_path(self.client.session), {})

    @cached_property
    def references(self) -> dict[str, set[pane_launch.StaffLaunchReference | pane_launch.NativeLaunchReference]]:
        return pane_launch.index_reference_names(self.membership, self.entries)

    @cached_property
    def evidence(self) -> pane_launch.NativePaneEvidence:
        panes = [dict(pane) for pane in self.panes]
        scan = self.client.scan_row_panes(self.membership, panes, launches=self.entries)
        return pane_launch.NativePaneEvidence(panes, scan)

    @cached_property
    def registry(self) -> dict[str, session_records.RegistryRead] | None:
        deadline = worker_lifecycle.effective_deadline()
        try:
            reading = sessions.read_registry(deadline=deadline, single_scan=True)
        except session_records.RegistryReadExpired:
            return None
        if reading.unreadable:
            return None
        by_session: dict[str, list[session_records.RegistryObservation]] = {}
        for observation in reading.entries:
            by_session.setdefault(observation.record["sessionId"], []).append(observation)
        return {identity: session_records.RegistryRead(tuple(entries), ())
                for identity, entries in by_session.items()}

    def session_liveness(self, identity: str
                         ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
        registry = self.registry
        if registry is None:
            # The targeted read can exclude an incomplete record for another session.
            return sessions.session_liveness(identity)
        with session_records.use_registry_for_liveness(registry.get(identity, session_records.RegistryRead((), ()))):
            return sessions.session_liveness(identity)

    def process_info(self, pane: str) -> object:
        return self.client.result("pane", "process-info", "--pane", pane).get("process_info")


@dataclass
class MoveBatch:
    members: dict[str, ResolvedMoveMember]
    intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget
    origin: NewMoveRequest | DetachedMoveRequest | moves.PendingMoveRequest
    target: str
    worker_reads: worker.MoveWorkerReads | None = field(default=None, init=False)
    is_retry_command: bool = False
    automatic: bool = field(default=False, kw_only=True)
    restart: bool = field(default=False, kw_only=True)
    transfer_held: bool = field(default=False, kw_only=True)
    request_id: str = field(default_factory=lambda: uuid4().hex)
    results: dict[str, MoveResult] = field(default_factory=dict)
    native_sessions: dict[str, str] = field(default_factory=dict)
    user_command: bool = False
    claimed: set[str] = field(default_factory=set)
    queued: set[str] = field(default_factory=set)
    deadline: float = math.inf
    recoveries: dict[str, HolderRecovery] = field(default_factory=dict)
    progress: MoveBatchProgress | NoMoveProgress = field(default_factory=NoMoveProgress)
    destinations: dict[str, str] = field(default_factory=dict)
    initiator: moves.MoveInitiator = moves.MoveInitiator.HAND
    recovering: set[str] = field(default_factory=set)
    alerted: set[str] = field(default_factory=set)
    failed_before_claim: dict[str, str] = field(default_factory=dict)
    trust_failures: dict[Path, dict[str, str]] = field(default_factory=dict)
    launch_entries: Mapping[str, pane_record.PaneLaunch] = field(default_factory=dict[str, pane_record.PaneLaunch])
    source_accounts: dict[str, str] = field(default_factory=dict)
    saved_retries: dict[str, moves.SavedMoveRequestKey] = field(default_factory=dict)
    superseded_groups: dict[str, moves.MemberMoveRequest] = field(default_factory=dict)
    preparation: moves.MovePreparation | None = None
    admitted_at: float = field(default_factory=time.monotonic)
    member_step_times: dict[str, dict[moves.MoveStep, float]] = field(default_factory=dict)
    progress_lock: RLock = field(default_factory=RLock)

    def record_member_step(self, session: str, step: moves.MoveStep, began: float) -> None:
        with self.progress_lock:
            times = self.member_step_times.setdefault(session, {})
            if step not in times:
                times[step] = monotonic() - began

    def preserves_saved_request(self) -> bool:
        return isinstance(self.origin, moves.PendingMoveRequest) and self.request_id == self.origin.request.request_id

    def is_retry(self, identity: str) -> bool:
        return identity in self.saved_retries or self.is_retry_command

    def admits_one_at_a_time(self, cause: moves.MoveCause, warn_seconds: int) -> bool:
        return (cause == "auto" and warn_seconds == 0 and not self.user_command
                and isinstance(self.intent, moves.SelectedGroupMove)
                and role_map.is_role_map_host()
                and isinstance(self.origin, (NewMoveRequest, DetachedScheduledMove)))

    def needs_transferred_claim(self) -> bool:
        return isinstance(self.origin, DetachedMoveRequest) and not isinstance(self.origin, DetachedScheduledMove)


_NEW_MOVE_REQUEST = NewMoveRequest()
_move_batch: ContextVar[MoveBatch] = ContextVar("move_batch")
_move_pass_panes: ContextVar[MoveSourcePanes | None] = ContextVar("move_pass_panes", default=None)
_move_panes: ContextVar[MoveSourcePanes | None] = ContextVar("move_panes", default=None)


@contextmanager
def _move_source_pass(record: StaffSnapshot) -> Generator[None]:
    token = _move_pass_panes.set(MoveSourcePanes(record))
    try:
        yield
    finally:
        _move_pass_panes.reset(token)


@contextmanager
def detached_moves() -> Generator[None]:
    """Keep move batches outside the maintenance part's kill boundary."""
    token = _detached_moves.set(True)
    try:
        yield
    finally:
        _detached_moves.reset(token)


def _tab_of(session: str, *, names: LaunchNames | LaunchNamesNotRead = _UNREAD_NAMES) -> herdr.TabSession | SessionNotFound:
    """Find an existing pane and retain its saved conversation when the herdr id is stale."""
    observed = _move_panes.get()
    client = observed.client if observed is not None else herdr.Herdr(herdr.shared_session())
    if observed is None:
        entries = pane_record.read(client.session)
        membership = (LaunchNames.read() if isinstance(names, LaunchNamesNotRead) else names).tab_record
        references = pane_launch.named_references(session, membership, entries)
    else:
        entries = observed.entries
        membership = observed.membership
        references = observed.references.get(session) or set()
    if not references:
        try:
            _ = staff.native_id(session)
        except staff.StaffRefused:
            return SessionNotFound(session)
        references.add(pane_launch.NativeLaunchReference(session))
    evidence = observed.evidence if observed is not None else pane_launch.ReadNativePanes.CURRENT
    tabs: dict[str, herdr.TabSession] = {}
    for reference in references:
        owner = membership.by_id(reference.id) if isinstance(reference, pane_launch.StaffLaunchReference) else None
        identity = str(owner.current_session) if owner is not None else (
            reference.session if isinstance(reference, pane_launch.NativeLaunchReference) else "")
        for pane in pane_launch.reference_panes(reference, membership, client, entries, evidence=evidence):
            pane_id = str(pane["pane_id"])
            tabs[pane_id] = herdr.TabSession(pane_id, str(pane.get("label") or ""),
                str(pane.get("workspace_id", "")), identity)
    if len(tabs) > 1:
        raise ValueError(f"{session}: several tabs match")
    return next(iter(tabs.values())) if tabs else SessionNotFound(session)


def _same_process(pid: int, started: str) -> bool:
    """Check the saved process and start time after registry removal."""
    deadline = worker_lifecycle.effective_deadline()
    identity = (sessions.process_liveness(pid, started) if deadline == math.inf
                else sessions.process_liveness(pid, started, deadline=deadline))
    if isinstance(identity, sessions.SessionLivenessUnknown):
        raise OSError(identity.reason)
    return isinstance(identity, sessions.LiveSessionProcess)


def _signal_process(pid: int, number: int) -> None:
    """Refuse proof signals unless herdr places the process in the selected workspace."""
    if number != 0 and "SHUTDOWN_PROOF_WORKSPACE" not in os.environ and (
            "STAFF_FILE" in os.environ or "SHUTDOWN_STATE_DIR" in os.environ):
        raise PermissionError(
            f"signal {number} to pid {pid} refused: isolated records require SHUTDOWN_PROOF_WORKSPACE")
    if number != 0 and "SHUTDOWN_PROOF_WORKSPACE" in os.environ:
        workspace = os.environ["SHUTDOWN_PROOF_WORKSPACE"]
        refusal = f"proof workspace {workspace!s}: signal {number} to pid {pid} refused"
        try:
            if not workspace or pid <= 0:
                raise ValueError("expected a workspace id and a positive pid")
            client = herdr.Herdr(herdr.shared_session())
            for pane in client.panes():
                if pane["workspace_id"] != workspace:
                    continue
                info = pane_reader.json_object(client.result(
                    "pane", "process-info", "--pane", pane["pane_id"]).get("process_info"), "proof process info")
                if any(isinstance(observed := pane_reader.json_object(process, "proof pane process").get("pid"), int)
                       and not isinstance(observed, bool) and observed == pid
                       for process in pane_reader.json_items(info.get("foreground_processes"), "proof pane processes")):
                    break
            else:
                raise ValueError("herdr did not place the pid in a workspace pane")
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            raise PermissionError(f"{refusal}: {error}") from error
    if number in (signal.SIGTERM, signal.SIGKILL):
        operation_deadline.check()
    os.kill(pid, number)


_launch_note_output = Lock()


def _record_launches(selected: list[str]) -> None:
    """Seed only selected panes while their Claude still exposes its launch flags."""
    if not selected:
        return
    try:
        client = herdr.Herdr(herdr.shared_session())
        entries = pane_record.read(client.session)
        record = staff.initial_snapshot()
        source = _profile_stop_source.get()
        references: set[pane_launch.StaffLaunchReference | pane_launch.NativeLaunchReference] = (
            {pane_launch.StaffLaunchReference(source.id)} if source is not None else
            {reference for name in selected for reference in pane_launch.named_references(name, record, entries)})
        identities = set(selected)
        for reference in references:
            if isinstance(reference, pane_launch.StaffLaunchReference):
                owner = record.by_id(reference.id)
                if owner is not None:
                    identities.add(str(owner.current_session))
            else:
                identities.add(reference.session)
        locations = {pane for pane, entry in entries.items()
                     if pane_launch.launch_reference(entry, record) in references}
        retained_references = {pane_launch.launch_reference(entry, record) for entry in entries.values()}
        locations.update(str(pane["pane_id"]) for reference in references - retained_references
            for pane in pane_launch.reference_panes(reference, record, client, entries))
        def selected_pane(pane: pane_reader.PaneIdentity) -> bool:
            return pane["pane_id"] in locations or pane["session_id"] in identities
        with _launch_note_output, redirect_stdout(StringIO()):
            _ = pane_record.seed(client.session, select=selected_pane)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        print(f"stop: launch note anomaly: {error}", file=sys.stderr)

def release_source(row: StaffRow, backend: ClaudeBackend | CodexBackend | BackendUnavailable) -> SourceRelease:
    """Resolve native stop evidence before creating the destination."""
    kind = "claude" if isinstance(backend, staff.ClaudeBackend) else "codex" if isinstance(backend, staff.CodexBackend) else ""
    result = stop(row.id, kind)
    if isinstance(result, SessionNotFound):
        return SourceUnresolved(f"{row.id}: lifecycle could not resolve the staff reference; check the staff row and retry")
    if isinstance(result, StopFailed):
        return SourceReleaseUnknown(f"{result.reason}; inspect the source session and retry")
    return SourceReleased()


@dataclass(frozen=True)
class ProfileSwitchPending:
    reason: str
    short_reason: str = field(default="", compare=False)


@dataclass(frozen=True)
class ProfileSwitchConfirmed:
    member: StaffRow
    note: str = ""


@dataclass(frozen=True)
class ProfileSwitchRolledBack:
    member: StaffRow
    reason: str


type ProfileSwitchResult = ProfileSwitchConfirmed | ProfileSwitchPending | ProfileSwitchRolledBack


@dataclass(frozen=True)
class ProfileSwitchStopped:
    needs_export: bool
    start: Callable[[], ProfileSwitchResult]


@dataclass(frozen=True)
class ProfileRollbackTarget:
    client: herdr.Herdr
    pane: ProfileSwitchPane
    foreground: herdr.ForegroundLaunch

    def verify(self, family: staff.NativeFamily, pid: int, process: pane_reader.NativeAgentProcess) -> None:
        try:
            current = self.pane.observe(self.client, family)
            if (current.pid, current.process.started, current.process.current_identity) == (
                    self.foreground.pid, self.foreground.process.started, self.foreground.process.current_identity
                    ) == (pid, process.started, process.current_identity):
                return
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            raise ValueError(f"{ROLLBACK_PANE_MISMATCH}: {error}") from error
        raise ValueError(ROLLBACK_PANE_MISMATCH)


ROLLBACK_PANE_MISMATCH = "the rollback destination does not match the saved pane and native ID"


_profile_stop_source: ContextVar[StaffRow | None] = ContextVar("profile_stop_source", default=None)
_profile_rollback_target: ContextVar[ProfileRollbackTarget | None] = ContextVar("profile_rollback_target", default=None)


def _matches_profile_source(row: StaffRow | None, source: StaffRow, session: str) -> bool:
    return row is not None and row.current_session == source.current_session == session and row.ownership == source.ownership


def _profile_switch_path(operation: str, member: str) -> Path:
    return shutdown_state_root() / "profile-switches" / moves.native_row_key(operation) / moves.native_row_key(member)


def profile_switch_is_fenced(row: StaffRow, operation: str, *, previous_operation: str = "") -> bool:
    """Keep the admitted profile after the operation fences its original owner."""
    return any(ProfileSwitchJournal.read(_profile_switch_path(candidate, row.id), row).step is not ProfileSwitchStep.ADMITTED
               for candidate in (operation, previous_operation) if candidate)


def profile_switch_needs_preflight(row: StaffRow, operation: str, *, previous_operation: str = "") -> bool:
    """Check whether the switch still needs to stop its source."""
    return is_test_kind(row.kind) and all(
        ProfileSwitchJournal.read(_profile_switch_path(candidate, row.id), row).needs_preflight
        for candidate in (operation, previous_operation) if candidate)


def profile_switch_is_terminal(row: StaffRow, operation: str) -> bool:
    """Check for a saved result before handling a later pause."""
    return ProfileSwitchJournal.read(_profile_switch_path(operation, row.id), row).terminal


def open_move_refusal(row: StaffRow, request: moves.MemberMoveRequest, *, failure: str = "") -> str:
    """Name the open move and the command that ends it. An account move adds the `failure` that stopped it.

    When no command can end an open switch, the refusal gives the reason. An equal `failure` is not repeated."""
    could_not_finish = f" The account move could not finish it: {failure}" if failure else ""
    worker = base_kind(row.kind) == "worker"
    is_open = f"{row.name}: the move to {request.account} is still open"
    held_worker = worker and staff.is_paused_or_exited(row)
    if held_worker:
        is_open += ", and the worker exited" if isinstance(row.exited, staff.Exited) else ", and the worker is paused"
    switch = request.driver is moves.ProfileFamilyMove.SWITCH
    reference = staff.command_reference(row)
    command = ["move", reference, request.account]
    can_finish = not worker if switch else not held_worker
    if switch:
        if not worker or held_worker:
            command = ["resume", reference]
        # Only a resume continues the switch of a paused member or an exited worker.
        only_resume = held_worker or isinstance(row.paused, staff.Paused)
        for saved in moves.profile_submissions():
            member = _move_member(saved, row.id)
            operation = "" if isinstance(member, NoOpenProfileMove) else member["operation_id"]
            if (operation or saved.operation_id) != request.operation:
                continue
            can_finish = True
            if saved.result or only_resume:
                continue
            scope, target = saved.request_target()
            if not isinstance(member, NoOpenProfileMove) and member["account"] != request.account:
                # An account move gave the switch another account, so only a move to that account finishes it.
                command = ["move", reference, request.account]
                continue
            command = ["set-model", scope.role, *(word for word in (target.model, target.effort) if word)]
            for option, value in (("--member", scope.member), ("--account", target.account),
                                  ("--request-id", saved.request_id), ("--preview-id", saved.preview_id)):
                command.extend((option, value) if value else ())
            if target.remove_override:
                command.append("--remove-override")
    if not can_finish:
        if not switch:
            return f"{is_open}.{could_not_finish}"
        # The command ends the switch from its claim, its journal and the model row.
        try:
            _ = _open_worker_switch(row, request, ProfileSwitchJournal.read(_profile_switch_path(request.operation, row.id), row))
            if not held_worker:
                command = ["move", reference, member_launch.configured_launch(row.id).account.label]
        except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
            reason = " ".join(str(error).splitlines())
            return f"{is_open}. The switch cannot be read: {reason}.{could_not_finish if failure != reason else ''}"
    return f"{is_open}. To finish it, run `agents {shlex.join(command)}`.{could_not_finish}"


class OpenMoveRefused(ValueError):
    """An open move of the member refuses a different move."""

    def __init__(self, row: StaffRow, request: moves.MemberMoveRequest) -> None:
        super().__init__(open_move_refusal(row, request))
        self.short_reason: str = f"An earlier move to {request.account} is not complete."


def _pending_after_error(error: Exception) -> ProfileSwitchPending:
    return ProfileSwitchPending(str(error), error.short_reason if isinstance(error, OpenMoveRefused) else "")


def _admit_profile_switch(row: StaffRow, request: moves.MemberMoveRequest) -> moves.MemberMoveClaim:
    """Admit a switch or recover its existing claim."""
    claims = moves.read_member_move_claims(row.id)
    if isinstance(claims.admitted, moves.MemberMoveClaim):
        if claims.admitted.request == request:
            moves.renew_profile_move_claim(row.id, claims.admitted)
            return claims.admitted
        raise OpenMoveRefused(row, claims.admitted.request)
    _ = moves.queue_member_move(row.id, request)
    claim = moves.admit_member_move(row.id, request, request.revision)
    if isinstance(claim, moves.NoAdmittedMemberMove):
        raise ValueError("the member move request changed before admission")
    moves.renew_profile_move_claim(row.id, claim)
    return claim


def _recover_deferred_profile_switch(row: StaffRow, previous_operation: str, request: moves.MemberMoveRequest,
                                     path: Path) -> None:
    claim = moves.read_member_move_claims(row.id).admitted
    if not isinstance(claim, moves.MemberMoveClaim):
        return
    previous_path = _profile_switch_path(previous_operation, row.id)
    previous_work = previous_path.with_suffix(".work.json")
    if claim.request != request:
        if claim.request != replace(request, operation=previous_operation):
            return
        if not previous_path.is_file():
            raise ValueError("the admitted profile switch has no journal")
        journal = ProfileSwitchJournal.read(previous_path, row)
        if journal.exported or journal.step not in (ProfileSwitchStep.ADMITTED, ProfileSwitchStep.FENCED, ProfileSwitchStep.STOPPED):
            raise ValueError("the deferred profile switch passed the export boundary")
        journal.save(path)
        try:
            work = previous_work.read_text(encoding="utf-8")
        except FileNotFoundError:
            if journal.step is not ProfileSwitchStep.ADMITTED:
                raise
        else:
            write_text_atomic(path.with_suffix(".work.json"), work, new_file_mode=0o600)
        moves.replace_admitted_member_move_request(row.id, claim, request)
    previous_work.unlink(missing_ok=True)
    previous_path.unlink(missing_ok=True)


def _with_task_lock[**P, R](function: Callable[Concatenate[StaffRow, P], R]
                            ) -> Callable[Concatenate[StaffRow, P], R | ProfileSwitchPending]:
    """Keep the dispatch and the end-of-turn hook of a worker out of its switch."""
    @wraps(function)
    def locked(row: StaffRow, *args: P.args, **kwargs: P.kwargs) -> R | ProfileSwitchPending:
        from scripts.agents import worker_switch
        from scripts.herdr import worker_panes

        with worker_switch.task_lock(row) as lock:
            if isinstance(lock, worker_panes.Kept):
                return ProfileSwitchPending(f"{row.name}: {lock.blocker}", lock.blocker)
            return function(row, *args, **kwargs)
    return locked


@_with_task_lock
def switch_profile(row: StaffRow, record: StaffSnapshot, settings: models_registry.LaunchSettings, account: str,
                   operation: str, revision: str, original: models_registry.LaunchSettings, *,
                   publish_profile: Callable[[], object], verify_profile: Callable[[], None],
                   restore_profile: Callable[[], None], pin_account: bool = False, retain_claim: bool = False,
                   legacy_group: bool = False, configuration: models_registry.LaunchModelConfiguration | None = None
                   ) -> ProfileSwitchResult:
    """Switch one owner and confirm its continuation."""
    with moves.profile_move_claim_renewals():
        stopped = stop_profile_switch(row, record, settings, account, operation, revision, original,
                                      publish_profile=publish_profile, verify_profile=verify_profile,
                                      restore_profile=restore_profile, pin_account=pin_account, retain_claim=retain_claim,
                                      legacy_group=legacy_group, configuration=configuration)
        if not isinstance(stopped, ProfileSwitchStopped):
            return stopped
        if stopped.needs_export:
            try:
                export_profile_switch(operation, (row.id,))
            except ValueError as error:
                return ProfileSwitchPending(str(error))
        return stopped.start()


class ProfileSwitchBackup(Protocol):
    def preflight_for_switch(self, *, members: tuple[staff.StaffId, ...]) -> None: ...

    def export_for_switch(self, *, operation: str, members: tuple[staff.StaffId, ...]) -> None: ...

    def restore_for_switch(self, *, member: staff.StaffId, destination: staff.StaffId, native_start: str,
                           account_home: Path) -> None: ...


def _profile_switch_backup() -> ProfileSwitchBackup:
    return cast(ProfileSwitchBackup, cast(object, import_module("scripts.backup.state_backup_peer")))


def preflight_profile_switch(members: tuple[staff.StaffId, ...]) -> None:
    _profile_switch_backup().preflight_for_switch(members=members)


def export_profile_switch(operation: str, members: tuple[staff.StaffId, ...]) -> None:
    _profile_switch_backup().export_for_switch(operation=operation, members=members)


def _left_live_switch(row: StaffRow) -> bool:
    """A live row returns to the old form only after its switch published an owner."""
    return row.kind in staff.LIVE_SWITCH_KINDS and isinstance(row.ownership, staff.LegacyOwnership)


def _switch_result(member: StaffRow, journal: ProfileSwitchJournal) -> ProfileSwitchConfirmed | ProfileSwitchRolledBack:
    if journal.step is not ProfileSwitchStep.ROLLED_BACK:
        return ProfileSwitchConfirmed(member, journal.note)
    reason = f"{journal.reason.rstrip('.')}. {journal.note[0].upper()}{journal.note[1:]}." if journal.note else journal.reason
    return ProfileSwitchRolledBack(member, reason)


def _end_profile_switch(member: StaffRow, journal: ProfileSwitchJournal, path: Path, claim: moves.MemberMoveClaim, *,
                        retain_claim: bool) -> ProfileSwitchResult:
    """Save the terminal journal before the live row and the claim leave the switch."""
    if journal.pane or journal.rollback_pane:
        _finish_profile_panes(journal)
    shutdown_record.forget_moved(member.id)
    kept = _keep_source_queue(journal)
    if isinstance(kept, ProfileSwitchPending):
        return kept
    kept.save(path)
    member = staff.end_live_switch(member)
    if not retain_claim and not moves.finish_member_move(member.id, claim):
        return ProfileSwitchPending("the profile move claim changed before completion")
    return _switch_result(member, kept)


class SwitchStepsOpen(Enum):
    CURRENT = "the switch has more steps than its end"


def _end_finished_switch(row: StaffRow, journal: ProfileSwitchJournal, path: Path, request: moves.MemberMoveRequest, *,
                         retain_claim: bool) -> ProfileSwitchResult | SwitchStepsOpen:
    """End a switch that has only its end open."""
    current = staff.authority_snapshot().by_id(row.id)
    left = current is not None and _left_live_switch(current)
    if journal.terminal:
        if current is None or not (left or current.current_session == journal.destination):
            return ProfileSwitchPending("the confirmed destination changed")
        current = staff.end_live_switch(current)
        if not retain_claim:
            admitted = moves.read_member_move_claims(row.id).admitted
            if isinstance(admitted, moves.MemberMoveClaim) and admitted.request.operation == request.operation:
                if not moves.finish_member_move(row.id, admitted):
                    return ProfileSwitchPending("the profile move claim changed before completion")
        _finish_profile_panes(journal)
        return _switch_result(current, journal)
    if current is None or not left or journal.step is ProfileSwitchStep.ADMITTED:
        return SwitchStepsOpen.CURRENT
    # The member started a new conversation after the switch published its session.
    source = journal.source
    journal = (replace(journal, step=ProfileSwitchStep.ROLLED_BACK, version=1, destination=source.current_session)
               if current.home == source.home else replace(journal, step=ProfileSwitchStep.WORK_CONFIRMED))
    return _end_profile_switch(current, journal, path, _admit_profile_switch(current, request), retain_claim=retain_claim)


def _read_source_queue(source: StaffRow, journal: ProfileSwitchJournal) -> ProfileSwitchJournal:
    """Save the messages that the Codex source accepted but did not start."""
    from scripts.message import switch_queue

    session = str(source.current_session)
    try:
        entries = (switch_queue.read_source_queue(source.home.path, session) if isinstance(source.home, staff.SessionHome)
                   else switch_queue.QueueUnreadable("the account home is unknown"))
    except (OSError, ValueError) as error:
        entries = switch_queue.QueueUnreadable(str(error))
    if isinstance(entries, switch_queue.QueueUnreadable):
        note = f"cannot read the unread messages of {session}: {entries.reason}"
        print(f"anomaly: {source.name}: {note}", file=sys.stderr)
        return replace(journal, note=note)
    # A repeat after the stop finds an empty queue. Keep the messages of the first read.
    if journal.queued and isinstance(source.home, staff.SessionHome):
        try:
            entries += switch_queue.without_received(source.home.path, session, journal.queued)
        except (OSError, ValueError) as error:
            print(f"anomaly: {source.name}: cannot check the unread messages of {session}: {error}", file=sys.stderr)
            entries += tuple(entry for entry in journal.queued if entry not in entries)
    # An empty queue after the stop does not prove that the first read was complete.
    return replace(journal, queued=entries, note="" if entries else journal.note)


def _keep_source_queue(journal: ProfileSwitchJournal) -> ProfileSwitchJournal | ProfileSwitchPending:
    """Keep the saved messages for the member. After an error they stay in the journal for a repeat."""
    from scripts.message import switch_queue

    source, entries = journal.source, journal.queued
    try:
        if entries and journal.step is ProfileSwitchStep.ROLLED_BACK and isinstance(source.home, staff.SessionHome):
            entries = switch_queue.without_received(source.home.path, str(source.current_session), entries)
        if entries:
            switch_queue.keep_for_member(source.id, entries)
    except (OSError, ValueError, staff.StaffRefused) as error:
        messages = ", ".join(entry.message_id for entry in entries)
        return ProfileSwitchPending(f"{source.name}: the session runs, but the unread messages {messages} of "
                                    + f"{source.current_session} are not saved: {error}",
                                    "The session runs, but its unread messages are not saved.")
    return replace(journal, queued=())


@_with_task_lock
def stop_profile_switch(row: StaffRow, record: StaffSnapshot, settings: models_registry.LaunchSettings, account: str,
                        operation: str, revision: str, original: models_registry.LaunchSettings, *,
                        publish_profile: Callable[[], object], verify_profile: Callable[[], None],
                        restore_profile: Callable[[], None], pin_account: bool, retain_claim: bool, previous_operation: str = "",
                        preflight_checked: bool = False, legacy_group: bool = False,
                        configuration: models_registry.LaunchModelConfiguration | None = None
                        ) -> ProfileSwitchStopped | ProfileSwitchResult:
    """Save the switch journal, fence the owner and prove the source stopped."""
    from scripts.agents import restart
    from scripts.direct import phase_reservation
    from scripts.production import worker_admission

    path = _profile_switch_path(operation, row.id)
    before = original.kind
    try:
        request = moves.MemberMoveRequest(operation, revision, account, moves.ProfileFamilyMove.SWITCH)
        if previous_operation:
            _recover_deferred_profile_switch(row, previous_operation, request, path)
        journal = ProfileSwitchJournal.read(path, row)
        if legacy_group:
            journal = replace(journal, exported=None)
        source = journal.source
        ended = _end_finished_switch(row, journal, path, request, retain_claim=retain_claim)
        if not isinstance(ended, SwitchStepsOpen):
            return ended
        work_path = path.with_suffix(".work.json")
        if journal.step is ProfileSwitchStep.ADMITTED:
            staff.require_delivery_family(row.id, settings.kind)
        if journal.step is ProfileSwitchStep.ROLLBACK_RESERVED:
            claim = _admit_profile_switch(source, request)
            return _recover_profile_source(record, original, settings.kind, operation, path, journal, claim,
                                           restore_profile, retain_claim=retain_claim)
        group = role_map.member_account_role(moves.member_group(row), settings.kind)
        if is_test_kind(row.kind):
            _ = moves.test_member_account(group, requested=account)
        launch = restart.prepare_profile_switch(row, record, settings, account, operation, configuration=configuration,
                                                started=bool(journal.destination),
                                                mode=restart.destination_code_mode(row, journal.source_mode))
        if journal.needs_preflight and not preflight_checked:
            preflight_profile_switch((row.id,))
        if journal.step is ProfileSwitchStep.ADMITTED:
            fenced_row = isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.fenced
            if row.kind in staff.LIVE_SWITCH_KINDS and not fenced_row:
                # The live source still works before its fence, so its row and its work can change.
                source = row
                work_path.unlink(missing_ok=True)
            if not isinstance(source.ownership, staff.RecordedOwnership):
                observed = herdr.read_conversation(source.current_session, before)
                stopped_source = (isinstance(observed, herdr.StoppedConversation) and row.kind in staff.LIVE_SWITCH_KINDS
                                  and (isinstance(source.paused, staff.Paused) or source.kind in ("producer", "worker")))
                if not stopped_source and (not isinstance(observed, herdr.LiveConversation) or observed.kind != before):
                    return ProfileSwitchPending("the current owner has no native proof")
        # A refused admission leaves the row in its old form.
        claim = _admit_profile_switch(source, request)
        if journal.step is ProfileSwitchStep.ADMITTED:
            if not isinstance(source.ownership, staff.RecordedOwnership):
                source = staff.record_switch_source(source, before, remote.local_machine(), started_at=journal.started)
            if base_kind(source.kind) in ("unit", "showrunner"):
                journal = replace(journal, source_mode=restart.source_code_mode(source))
            journal = replace(journal, source=source, source_settings=original)
            journal.save(path)
            try:
                work = cast(restart.ProfileWorkState, json.loads(work_path.read_text(encoding="utf-8")))
            except FileNotFoundError:
                work = restart.export_profile_work(launch)
            if "berth" not in work:
                work["berth"] = phase_reservation.capture_phase_handoff(source) or "no phase reservations"
                write_text_atomic(work_path, json.dumps(work), new_file_mode=0o600)
            _ = publish_profile()
            verify_profile()
            if accounts.check_profile_switch_account(settings.kind, account) != launch.account:
                raise ValueError("the destination account changed before the stop")
            if pin_account and not journal.account_applied:
                selection = moves.member_move_revision(group, member=row.id, target=account, test_member=is_test_kind(row.kind))
                action = (moves.MemberPinAction.PROFILE if group == "workers" and not is_test_kind(row.kind)
                          else moves.MemberPinAction.MOVE)
                if not selection or not moves.pin_member(row.id, group, account, expected_revision=selection,
                                                         test_member=is_test_kind(row.kind), action=action):
                    return ProfileSwitchPending("the destination account changed before the stop")
                journal = replace(journal, account_applied=True)
                journal.save(path)
            if moves.read_member_move_claims(row.id).admitted != claim:
                raise ValueError("the profile move claim changed before the stop")
            handoff = work.get("berth")
            if isinstance(handoff, dict):
                phase_reservation.verify_phase_handoff(source, handoff)
            source_pane = _profile_source_pane(source, record)
            # The member can take a delivery duty until the fence. A fenced member cannot take one.
            fenced = staff.fence_switch_owner(source, new_family=settings.kind)
            journal = replace(journal, source=fenced, step=ProfileSwitchStep.FENCED, source_pane=source_pane)
            journal.save(path)
        work = cast(restart.ProfileWorkState, json.loads(work_path.read_text(encoding="utf-8")))
        fenced = journal.source
        handoff = work.get("berth")
        if isinstance(handoff, dict):
            phase_reservation.verify_phase_handoff(fenced, handoff)
            launch = restart.retain_profile_berth(launch, handoff)
        if journal.step is ProfileSwitchStep.FENCED:
            active = staff.authority_snapshot().by_id(fenced.id)
            if not _matches_profile_source(active, fenced, fenced.current_session):
                raise ValueError("the fenced source changed before the stop")
            if before == "codex":
                journal = _read_source_queue(fenced, journal)
                journal.save(path)
            token = _profile_stop_source.set(fenced)
            try:
                stopped = stop(fenced.current_session, before)
            finally:
                _profile_stop_source.reset(token)
            if not isinstance(stopped, (Stopped, NotRunning)):
                return ProfileSwitchPending(stopped.reason if isinstance(stopped, StopFailed) else "source stop is unproved")
            if not isinstance(herdr.read_conversation(fenced.current_session, before), herdr.StoppedConversation):
                return ProfileSwitchPending("source stop is unproved")
            journal = replace(journal, step=ProfileSwitchStep.STOPPED)
            journal.save(path)
        if journal.needs_export:
            current = staff.authority_snapshot().by_id(fenced.id)
            if current is not None and isinstance(current.paused, staff.Paused):
                return ProfileSwitchPending("the member paused before the switch export")
        return ProfileSwitchStopped(journal.needs_export,
            lambda: _start_profile_switch(row, record, source, original, operation, path, journal, claim, launch, work,
                                          restore_profile, retain_claim=retain_claim))
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure,
            worker_admission.AdmissionRefused, subprocess.SubprocessError) as error:
        return _pending_after_error(error)


def _reserve_profile_destination(launch: ProfileSwitchLaunch, client: herdr.Herdr, path: Path,
                                 journal: ProfileSwitchJournal) -> ProfileSwitchJournal:
    """Save the reservation before opening or recovering its pane."""
    from scripts.agents import restart

    opening = journal.step in (ProfileSwitchStep.STOPPED, ProfileSwitchStep.EXPORTED)
    if opening:
        marker = (launch.arguments[launch.arguments.index("--session-id") + 1]
                  if launch.settings.kind == "claude" else uuid4().hex)
        journal = replace(journal, version=1, herdr_session=client.session, launch_marker=marker,
                          step=ProfileSwitchStep.PANE_RESERVED)
        journal.save(path)
    if journal.step is not ProfileSwitchStep.PANE_RESERVED or journal.pane or journal.destination or not journal.launch_marker:
        return journal
    if journal.herdr_session != client.session:
        raise ValueError("the Herdr session does not match the saved switch")
    marked = replace(launch, title=f"{launch.title} {journal.launch_marker}")
    saved_pane = None if opening else restart.find_open_profile_switch_pane(client, marked.title)
    if saved_pane is None:
        saved_pane = restart.open_profile_switch_pane(marked, client, journal.source_pane)
    journal = replace(journal, pane=saved_pane.pane, terminal_id=saved_pane.terminal)
    journal.save(path)
    return journal


def _profile_source_pane(source: StaffRow, record: StaffSnapshot) -> ProfileSwitchPane | NoSourcePane:
    try:
        client = herdr.Herdr(herdr.shared_session())
        panes = client.listed("pane")
        matches = client.scan_row_panes(record, panes).found.get(source.id, [])
        if len(matches) != 1:
            entries = pane_launch.read_valid_entries(pane_launch.record_directory() / f"{client.session}.json")
            recorded = {key for key, entry in entries.items() if pane_launch.reference_id(entry) == source.id}
            matches = [pane for pane in panes if pane.get("pane_id") in recorded]
        if len(matches) != 1:
            raise ValueError("no unique source pane")
        pane = matches[0]
        return ProfileSwitchPane(client.session, pane_reader.json_text(pane.get("pane_id"), "source pane"),
                                 pane_reader.json_text(pane.get("terminal_id"), "source terminal"))
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"anomaly: {source.name}: cannot save the source pane: {error}", file=sys.stderr)
        return NoSourcePane.UNSAVED


def _finish_profile_panes(journal: ProfileSwitchJournal) -> None:
    """Name the current pane and close only the previous terminals."""
    member = journal.source.id
    try:
        client = herdr.Herdr(herdr.shared_session())
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"anomaly: {member}: cannot open Herdr: {error}", file=sys.stderr)
        return

    current = journal.rollback_pane or journal.pane
    session = journal.rollback_herdr_session if journal.rollback_pane else journal.herdr_session
    terminal = journal.rollback_terminal if journal.rollback_pane else journal.terminal_id
    try:
        if session and session != client.session:
            raise ValueError("the Herdr session changed")
        _ = client.retitle_row(member, known=herdr.ExistingPane(current, terminal))
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"anomaly: {member}: cannot set the tab title: {error}", file=sys.stderr)

    path = pane_launch.record_directory() / f"{client.session}.json"
    try:
        entries = pane_launch.read_valid_entries(path)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        print(f"anomaly: {member}: cannot read the pane records: {error}", file=sys.stderr)
        entries = {}

    targets: list[ProfileSwitchPane] = []
    if isinstance(journal.source_pane, ProfileSwitchPane):
        targets.append(journal.source_pane)
    if journal.rollback_pane and journal.pane:
        targets.append(ProfileSwitchPane(journal.herdr_session, journal.pane, journal.terminal_id))

    for target in targets:
        if target.pane == current:
            continue
        try:
            if target.session != client.session:
                raise ValueError("the Herdr session changed")
            saved = entries.get(target.pane)
            if client.close_empty_shell_pane(target.pane, terminal=target.terminal) and saved is not None:
                pane_launch.retire_launch(path, target.pane, saved)
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            print(f"anomaly: {member}: cannot finish cleanup of {target.pane}: {error}", file=sys.stderr)


@_with_task_lock
def _start_profile_switch(row: StaffRow, record: StaffSnapshot, source: StaffRow, original: models_registry.LaunchSettings,
                          operation: str, path: Path, journal: ProfileSwitchJournal, claim: moves.MemberMoveClaim,
                          launch: ProfileSwitchLaunch, work: ProfileWorkState, restore_profile: Callable[[], None], *,
                          retain_claim: bool) -> ProfileSwitchResult:
    """Start the destination after export and confirm its continuation."""
    from scripts.agents import restart, worker_switch
    from scripts.direct import phase_reservation
    from scripts.production import worker_admission

    before = original.kind
    settings = launch.settings
    fenced = journal.source
    handoff = work.get("berth")
    try:
        if is_test_kind(row.kind):
            group = role_map.member_account_role(moves.member_group(row), settings.kind)
            _ = moves.test_member_account(group, requested=launch.account.label)
        if journal.needs_export:
            step = ProfileSwitchStep.EXPORTED if journal.step is ProfileSwitchStep.STOPPED else journal.step
            journal = replace(journal, step=step, exported=True)
            journal.save(path)
        current = staff.authority_snapshot().by_id(fenced.id)
        if current is None or not isinstance(fenced.ownership, staff.RecordedOwnership):
            return ProfileSwitchPending("the fenced source is unavailable")
        current_owner = current.ownership
        fenced_generation = current.current_session == fenced.current_session and current_owner == fenced.ownership
        proved_successor = (journal.destination and current.current_session == journal.destination
                            and isinstance(current_owner, staff.RecordedOwnership) and not current_owner.fenced
                            and current_owner.generation == fenced.ownership.generation + 1
                            and current_owner.family == settings.kind and current.home == launch.home)
        if not fenced_generation and not proved_successor:
            return ProfileSwitchPending("the member owner changed before destination start")
        if moves.read_member_move_claims(row.id).admitted != claim:
            return ProfileSwitchPending("the profile move claim changed before destination start")
        if fenced_generation and base_kind(row.kind) == "worker":
            worker_switch.settle_finished_task(current, Path(work["run"]), staff.authority_snapshot())
        client = herdr.Herdr(herdr.shared_session())
        journal = _reserve_profile_destination(launch, client, path, journal)

        def bind_destination(identity: staff.StaffId) -> None:
            nonlocal journal
            if identity == fenced.current_session:
                raise ValueError("the destination uses the fenced source native ID")
            if not journal.destination:
                bound = replace(journal, destination=identity)
                bound.save(path)
                journal = bound

        try:
            if journal.step is ProfileSwitchStep.PANE_RESERVED and not journal.destination and not journal.launch_marker:
                if journal.herdr_session and journal.herdr_session != client.session:
                    raise ValueError("the Herdr session does not match the saved switch")
                restart.verify_unstarted_profile_pane(client, journal.pane, journal.terminal_id)
                raise restart.ProfileDestinationNotStarted("the switch has no saved launch marker")
            saved_pane = saved_switch_pane(journal, current, settings.kind, legacy_client=client)
            if not journal.version:
                journal = replace(journal, version=1, herdr_session=saved_pane.session, terminal_id=saved_pane.terminal)
                journal.save(path)
            if journal.destination:
                start = restart.SavedProfileDestination(saved_pane, journal.destination)
            else:
                if not journal.launch_marker:
                    raise ValueError("the switch has no saved launch marker")
                start = restart.NewProfileDestination(saved_pane, journal.launch_marker, bind_destination)
            launch = replace(launch, start=start)
            destination = restart.start_profile_destination(launch, journal.pane, client, started_at=journal.started)
        except restart.ProfileDestinationNotStarted as error:
            return _recover_profile_source(record, original, settings.kind, operation, path,
                                           replace(journal, reason=str(error)), claim, restore_profile,
                                           retain_claim=retain_claim)
        except restart.ProfileDestinationRejected as error:
            if error.identity != journal.destination:
                raise ValueError("the failed destination does not match the saved switch") from error
            return _recover_profile_source(record, original, settings.kind, operation, path,
                replace(journal, reason=str(error)), claim, restore_profile,
                retain_claim=retain_claim)
        except herdr_types.HerdrFailure as error:
            if error.code != "pane_not_found":
                raise
            if journal.destination and not isinstance(herdr.read_conversation(journal.destination, settings.kind),
                                                      herdr.StoppedConversation):
                return ProfileSwitchPending("the missing destination pane has no stop proof")
            return _recover_profile_source(record, original, settings.kind, operation, path,
                                           replace(journal, reason=str(error)), claim, restore_profile,
                                           retain_claim=retain_claim)
        if (destination.pane != journal.pane or destination.identity == fenced.current_session
                or (journal.destination and destination.identity != journal.destination)):
            raise ValueError("the destination does not match the saved switch")
        journal = replace(journal, destination=destination.identity, step=ProfileSwitchStep.DESTINATION_PROVED)
        journal.save(path)
        if isinstance(handoff, dict):
            if moves.read_member_move_claims(row.id).admitted != claim:
                return ProfileSwitchPending("the profile move claim changed before the Berth binding")
            phase_reservation.bind_phase_handoff(fenced, destination.identity, operation, handoff)
        if journal.exported is not None and is_test_kind(fenced.kind):
            _profile_switch_backup().restore_for_switch(member=fenced.id, destination=destination.identity,
                                                        native_start=destination.proof.encode(), account_home=launch.home.path)
        if isinstance(launch.admission, worker_admission.WorkerStartAllowed) and row.current_session == fenced.current_session:
            published = worker_admission.publish_switch_worker(launch.admission, fenced, destination.identity,
                                                                destination.proof, launch_home=launch.home).row
        else:
            published = staff.publish_switch_owner(fenced, destination.identity, destination.proof, home=launch.home,
                                                   code_mode=journal.source_mode)
        _ = pane_launch.staff_admitted(published)
        restart.restore_profile_work(launch, fenced, published, work)
        moves.transfer_profile_move_request(fenced.current_session, published.current_session)
        outcome = restart.resume_profile_work(launch, published, journal.pane, source, before, operation,
                                              journal.started, client)
        if isinstance(outcome, herdr.PromptNotSubmitted):
            # The new session gets its messages now. The repeat keeps each of them once.
            _ = _keep_source_queue(journal)
            return ProfileSwitchPending(f"continuation unconfirmed: {outcome.reason}")
        return _end_profile_switch(published, replace(journal, step=ProfileSwitchStep.WORK_CONFIRMED), path, claim,
                                   retain_claim=retain_claim)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure,
            worker_admission.AdmissionRefused, subprocess.SubprocessError) as error:
        return _pending_after_error(error)


def _account_label(family: staff.NativeFamily, home: Path) -> str:
    """Name the account of a home folder for its program."""
    return accounts.claude_config_label(home) if family == "claude" else accounts.codex_home_label(home)


def _recover_profile_source(record: StaffSnapshot, original: models_registry.LaunchSettings, failed_family: staff.NativeFamily,
                            operation: str, path: Path, journal: ProfileSwitchJournal, claim: moves.MemberMoveClaim,
                            restore_profile: Callable[[], None], *, retain_claim: bool,
                            ) -> ProfileSwitchResult:
    """Recover the original native session after a definite destination failure."""
    from scripts.agents import restart
    from scripts.direct import phase_reservation

    source = journal.source
    if not isinstance(source.home, staff.SessionHome):
        return ProfileSwitchPending("the original account is unproved")
    label = _account_label(original.kind, source.home.path)
    home = source.home
    if is_test_kind(source.kind):
        group = role_map.member_account_role(moves.member_group(source), original.kind)
        test_account = moves.test_member_account(group)
        if test_account.label != label:
            label = test_account.label
            account = accounts.check_profile_switch_account(original.kind, label)
            home = staff.SessionHome(account.dir if isinstance(account, accounts.NamedAccount) else account.home)
    current = staff.authority_snapshot().by_id(source.id)
    if current is None or current.current_session not in (source.current_session, journal.destination):
        return ProfileSwitchPending("the original profile owner changed")
    if (not journal.version and current.current_session != source.current_session
            and not legacy_destination_owner(journal, current, failed_family)):
        return ProfileSwitchPending("the legacy successor has no ownership receipt")
    if journal.step is not ProfileSwitchStep.ROLLBACK_RESERVED:
        expected = source if current.current_session == source.current_session else current
        # A repeat checks the old session against the settings that this start gives it.
        journal = replace(journal, step=ProfileSwitchStep.ROLLBACK_RESERVED, rollback_owner=expected, source_settings=original)
        journal.save(path)
    elif journal.source_settings != original and isinstance(
            herdr.read_conversation(source.current_session, original.kind), herdr.StoppedConversation):
        # The earlier start failed, and this start uses other settings.
        journal = replace(journal, source_settings=original)
        journal.save(path)
    client = herdr.Herdr(herdr.shared_session())
    expected = journal.rollback_owner if isinstance(journal.rollback_owner, staff.StaffRow) else source
    rollback_target: ProfileRollbackTarget | None = None
    if journal.destination:
        destination = herdr.read_conversation(journal.destination, failed_family)
        if isinstance(destination, herdr.LiveConversation):
            owner = staff.authority_snapshot().by_current_session(journal.destination)
            if owner is not None and owner.id != source.id:
                return ProfileSwitchPending("the failed destination belongs to another member")
            try:
                saved_pane = saved_switch_pane(journal, current, failed_family, legacy_client=client)
                foreground = saved_pane.observe(client, failed_family)
                if foreground.process.current_identity != journal.destination:
                    return ProfileSwitchPending(ROLLBACK_PANE_MISMATCH)
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                return ProfileSwitchPending(f"{ROLLBACK_PANE_MISMATCH}: {error}")
            rollback_target = ProfileRollbackTarget(client, saved_pane, foreground)
        elif not isinstance(destination, herdr.StoppedConversation):
            return ProfileSwitchPending("the failed destination has no stop proof")
    if expected.current_session != source.current_session and current.current_session == expected.current_session:
        expected = staff.fence_switch_owner(expected)
        current = expected
    if rollback_target is not None:
        token = _profile_rollback_target.set(rollback_target)
        try:
            stopped = stop(journal.destination, failed_family, exact_native=True)
        finally:
            _profile_rollback_target.reset(token)
        if isinstance(stopped, StopFailed):
            return ProfileSwitchPending(stopped.reason)
        if not isinstance(stopped, (Stopped, NotRunning)) or not isinstance(
                herdr.read_conversation(journal.destination, failed_family), herdr.StoppedConversation):
            return ProfileSwitchPending("the failed destination has no stop proof")
    launch = restart.prepare_profile_switch(replace(current, home=home), record, original, label, operation,
                                            resume_source=True, mode=journal.source_mode)
    work = cast(restart.ProfileWorkState, json.loads(path.with_suffix(".work.json").read_text(encoding="utf-8")))
    handoff = work.get("berth")
    if isinstance(handoff, dict):
        phase_reservation.verify_phase_handoff(source, handoff)
        launch = restart.retain_profile_berth(launch, handoff)
    if current.current_session != source.current_session:
        launch = restart.resume_proved_profile_destination(launch, source.current_session)
    if not journal.rollback_pane:
        reserved = restart.find_open_profile_switch_pane(client, launch.title)
        if reserved is None:
            reserved = restart.open_profile_switch_pane(launch, client, journal.source_pane)
        journal = replace(journal, rollback_pane=reserved.pane, rollback_owner=expected,
                          rollback_herdr_session=reserved.session, rollback_terminal=reserved.terminal)
        journal.save(path)
    rollback_pane = restart.ProfileSwitchPane(journal.rollback_herdr_session, journal.rollback_pane, journal.rollback_terminal)
    if not journal.rollback_terminal:
        # An old rollback can reuse a running owner only when staff proves its native ID.
        if current.current_session != source.current_session:
            return ProfileSwitchPending("the legacy rollback has no proved source pane")
        rollback_pane = restart.ProfileSwitchPane(client.session, journal.rollback_pane, client.command_terminal(journal.rollback_pane))
        if rollback_pane.observe(client, original.kind).process.current_identity != source.current_session:
            return ProfileSwitchPending("the legacy rollback has no proved source pane")
        journal = replace(journal, rollback_herdr_session=rollback_pane.session, rollback_terminal=rollback_pane.terminal)
        journal.save(path)
    launch = replace(launch, start=restart.ProfileSourceRecovery(rollback_pane, source.current_session))
    # The start of a Claude source refuses a model row of the other family.
    restore_profile()
    recovered = restart.start_profile_destination(launch, journal.rollback_pane, client, started_at=journal.started)
    if (recovered.pane, recovered.identity) != (journal.rollback_pane, source.current_session):
        return ProfileSwitchPending("the rollback did not resume the original native ID")
    if isinstance(handoff, dict):
        if moves.read_member_move_claims(source.id).admitted != claim:
            return ProfileSwitchPending("the profile move claim changed before the Berth binding")
        phase_reservation.bind_phase_handoff(expected, recovered.identity, operation, handoff)
    # A published destination can hold a new Code Mode mark. The old row returns with its own mark.
    mode = (staff.UnchangedCodeMode.CURRENT if expected.current_session == source.current_session else source.code_mode)
    published = staff.publish_switch_owner(expected, recovered.identity, recovered.proof, home=launch.home, code_mode=mode)
    _ = pane_launch.staff_admitted(published)
    restart.restore_profile_work(launch, source, published, work)
    if journal.destination:
        moves.transfer_profile_move_request(journal.destination, published.current_session)
    # The old session can be without quota, so the way back does not wait for its first turn.
    try:
        outcome = restart.resume_profile_work(launch, published, journal.rollback_pane, source, original.kind, operation,
                                              journal.started, client)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        outcome = herdr.PromptNotSubmitted(str(error))
    if isinstance(outcome, herdr.PromptNotSubmitted):
        print(f"anomaly: {source.name}: the first prompt is not confirmed: {outcome.reason}", file=sys.stderr)
        reason = f"{journal.reason.rstrip('.')}. The old session is back on {label}. Its first prompt is not confirmed."
        journal = replace(journal, reason=reason)
    return _end_profile_switch(published, replace(journal, step=ProfileSwitchStep.ROLLED_BACK, version=1,
                                                  destination=recovered.identity), path, claim, retain_claim=retain_claim)


def _bind_unsaved_destination(journal: ProfileSwitchJournal, family: staff.NativeFamily) -> ProfileSwitchJournal:
    """Find the session of a start that ended before the journal saved its ID."""
    from scripts.agents import restart

    if journal.step is not ProfileSwitchStep.PANE_RESERVED or journal.destination or not journal.pane:
        return journal
    client = herdr.Herdr(herdr.shared_session())
    try:
        restart.verify_unstarted_profile_pane(client, journal.pane, journal.terminal_id)
        return journal
    except ValueError:
        pane = restart.ProfileSwitchPane(journal.herdr_session, journal.pane, journal.terminal_id)
        return replace(journal, destination=str(pane.observe(client, family).process.current_identity))


def _return_to_source(row: StaffRow, record: StaffSnapshot, original: models_registry.LaunchSettings,
                      request: moves.MemberMoveRequest, restore_profile: Callable[[], None]) -> ProfileSwitchResult:
    """End an open switch whose model row names the program of the source again."""
    from scripts.agents import restart, worker_switch

    failed_family: staff.NativeFamily = "claude" if original.kind == "codex" else "codex"
    path = _profile_switch_path(request.operation, row.id)
    try:
        journal = ProfileSwitchJournal.read(path, row)
        ended = _end_finished_switch(row, journal, path, request, retain_claim=False)
        if not isinstance(ended, SwitchStepsOpen):
            return ended
        claim = _admit_profile_switch(row, request)
        if journal.step is ProfileSwitchStep.ADMITTED:
            journal = replace(journal, source=staff.fence_switch_owner(journal.source), step=ProfileSwitchStep.FENCED)
        source = journal.source
        if journal.step is not ProfileSwitchStep.ROLLBACK_RESERVED:
            journal = replace(journal, reason=f"the model row names {original.kind} again")
        if journal.step is ProfileSwitchStep.FENCED:
            conversation = herdr.read_conversation(source.current_session, original.kind)
            if isinstance(conversation, herdr.LiveConversation) and isinstance(source.home, staff.SessionHome):
                # The source did not stop. It gets its ownership back and keeps its pane.
                published = staff.publish_switch_owner(
                    source, source.current_session, staff.NativeOwnerStart(original.kind, remote.local_machine(), journal.started),
                    home=source.home)
                return _end_profile_switch(published, replace(journal, step=ProfileSwitchStep.ROLLED_BACK,
                                                              destination=source.current_session), path, claim, retain_claim=False)
            if not isinstance(conversation, herdr.StoppedConversation):
                return ProfileSwitchPending("source stop is unproved")
        if base_kind(row.kind) == "worker" and row.current_session == source.current_session:
            work = cast(restart.ProfileWorkState, json.loads(path.with_suffix(".work.json").read_text(encoding="utf-8")))
            worker_switch.settle_finished_task(source, Path(work["run"]), staff.authority_snapshot())
        return _recover_profile_source(record, original, failed_family, request.operation, path,
                                       _bind_unsaved_destination(journal, failed_family), claim, restore_profile,
                                       retain_claim=False)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return _pending_after_error(error)


class StopWithoutIdleCheck(Enum):
    CURRENT = "use the regular stop policy"


def stop(session: str, kind: str = "", *, deadline: float = math.inf,
         codex: herdr.CodexConversations | None = None, exact_native: bool = False,
         on_target: Callable[[staff.SessionProcessGeneration], None] | None = None,
         idle_restart: herdr.IdleRestartSource | StopWithoutIdleCheck = StopWithoutIdleCheck.CURRENT) -> StopResult:
    try:
        source = _profile_stop_source.get()
        row_lock = staff.slot_operation(source.id, source.name) if source is not None else staff.row_operation(session)
        with operation_deadline.within(deadline), row_lock:
            shared: StopTargetArguments = {"codex": codex} if codex is not None else {}
            if on_target is not None:
                shared["on_target"] = on_target
            if isinstance(idle_restart, herdr.IdleRestartSource):
                return _stop_recorded(session, kind, idle_restart=idle_restart, **shared)
            if exact_native:
                return _stop(staff.native_id(session), kind, exact_native=True, **shared)
            return _stop_recorded(session, kind, **shared)
    except TimeoutError as error:
        reason = str(error)
        return StopFailed(session, reason if "deadline passed" in reason else f"deadline passed; {reason}")


def _stop_staff_row(record: StaffSnapshot, reference: str) -> StaffRow | None:
    row = record.by_member_reference(reference)
    if row is not None:
        return row
    matches = [item for item in record.rows if item.name == reference]
    return matches[0] if len(matches) == 1 else None


def stop_producer(identity: StaffId, why: str, *, deadline: float,
                  save_exit_after_stop: bool = False) -> StopResult:
    """Protect an intentional producer stop with a hold under the row lock."""
    with staff.row_operation(identity):
        row = staff.initial_snapshot().rows_by_id.get(identity)
        if row is None or base_kind(row.kind) != "producer":
            return SessionNotFound(identity)
        machine = member_machine(row)
        if machine and machine != remote.local_machine() and machine != remote.this_machine():
            return StopFailed(str(row.current_session), f"session is on {machine}")
        new_hold = not isinstance(row.exited, staff.Exited)
        if new_hold:
            if save_exit_after_stop:
                _ = staff.pause(identity, why)
            else:
                _ = staff.exit(identity, why)
        result = stop(identity, deadline=deadline)
        if isinstance(result, (Stopped, NotRunning)) and result.session_id != row.current_session:
            result = StopFailed(str(row.current_session), "the producer conversation changed before the stop")
        if isinstance(result, (Stopped, NotRunning)):
            shutdown_record.update(started=[], pending=[identity])
            if new_hold and save_exit_after_stop:
                _ = staff.exit(identity, why)
        elif new_hold:
            _ = staff.set_hold(identity, row.paused)
        return result


def _stop_recorded(session: str, kind: str = "", *,
                   codex: herdr.CodexConversations | None = None,
                   on_target: Callable[[staff.SessionProcessGeneration], None] | None = None,
                   idle_restart: herdr.IdleRestartSource | StopWithoutIdleCheck = StopWithoutIdleCheck.CURRENT) -> StopResult:
    """Stop on purpose; retain its launch for an explicit resume, not crash recovery."""
    from scripts.herdr import worker_panes
    from scripts.production import session_staff

    try:
        record = staff.initial_snapshot()
    except (OSError, ValueError):
        record = staff.StaffSnapshot(())
    source = _profile_stop_source.get()
    row = record.by_id(source.id) if source is not None else _stop_staff_row(record, session)
    if source is not None and not _matches_profile_source(row, source, session):
        return StopFailed(session, "the fenced source changed before the stop")
    if isinstance(idle_restart, herdr.IdleRestartSource) and (row is None or row.current_session != idle_restart.identity):
        return StopFailed(session, "The staff binding changed before the stop")
    if row is not None and row.is_document_worker:
        return stop_document_job(record, row)
    before = None
    if row is not None and base_kind(row.kind) == "worker" and not isinstance(idle_restart, herdr.IdleRestartSource):
        worker = session_staff.worker_backend(record, row.id)
        if isinstance(worker, session_staff.RecordedWorker):
            kind = worker.backend.family
        if isinstance(row.parent, staff.ReportsTo):
            before = next((item for item in worker_panes.observe(row.parent.id, record) if item.row.id == row.id), None)
    if isinstance(before, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker)):
        return StopFailed(str(before.row.current_session), before.reason)
    if isinstance(before, worker_panes.StoppedWorker) and isinstance(
            _worker_stopped(before, kind, codex=codex), NotRunning):
        result: StopResult = NotRunning(str(before.row.current_session))
    else:
        shared: StopTargetArguments = {"codex": codex} if codex is not None else {}
        if on_target is not None:
            shared["on_target"] = on_target
        if isinstance(idle_restart, herdr.IdleRestartSource):
            result = _stop(session, kind, exact_native=True, idle_restart=idle_restart, **shared)
        else:
            if source is not None and base_kind(source.kind) == "producer" and (kind == "claude" or kind == "codex"):
                publication = pane_launch.ProducerProfileStop(source.id, source.current_session, kind)
                with pane_launch.producer_publication_configuration(publication):
                    _record_launches([session])
            else:
                _record_launches([session])
            result = _stop(session, kind, **shared)
        after = (None if codex is None else herdr.CodexConversations(
            {identity: pids for identity, pids in codex.live.items() if identity != result.session_id},
            codex.unknown)) if isinstance(result, (Stopped, NotRunning)) else codex
        if isinstance(before, (worker_panes.OpenWorker, worker_panes.StoppedWorker)) and isinstance(result, (Stopped, NotRunning)):
            proof = _worker_stopped(before, kind, codex=after)
            if isinstance(proof, StopFailed):
                return proof
    if isinstance(result, (Stopped, NotRunning)):
        _retire_prompt(result.session_id)
    if isinstance(result, Stopped):
        try:
            if isinstance(idle_restart, herdr.IdleRestartSource):
                pane_record.end(idle_restart.client.session, idle_restart.pane, result.session_id, record=record)
            else:
                owner = herdr.shared_session()
                for pane, entry in pane_record.read(owner).items():
                    member = record.by_member_reference(pane_launch.reference_id(entry))
                    if pane_launch.reference_id(entry) == result.session_id or (member is not None and member.current_session == result.session_id):
                        pane_record.end(owner, pane, result.session_id, record=record)
        except (OSError, ValueError) as error:
            print(f"{result.session_id}: stop note anomaly: {error}", file=sys.stderr)
    return result


def stop_document_client(active: staff.ActiveDocumentJob) -> None:
    """Stop only the native client during an account move."""
    staff.require_current_owner(active.owner)
    result = _stop(active.owner.native_session, active.owner.family, exact_native=True)
    if not isinstance(result, (Stopped, NotRunning)):
        reason = result.reason if isinstance(result, StopFailed) else "The document client is missing."
        raise ValueError(f"{reason} {staff.DOCUMENT_JOB_STAFF_HELP}")


def stop_document_job(record: StaffSnapshot, row: StaffRow) -> StopResult:
    """Finish a fresh job without saving a worker resume."""
    from scripts.astra import astra_work
    from scripts.production import document_job

    active = staff.resolve_document_job(record, row.current_session)
    if not isinstance(active, staff.ActiveDocumentJob):
        return StopFailed(row.current_session, ("The document job owner is unproved. The job start publishes it. "
                           + f"{staff.DOCUMENT_JOB_CONTINUE_HELP} Then run `agents stop {row.id}` again."))
    try:
        folder = astra_work.job_folder(active.binding.job_id)
        pointer = folder.parent / "pending" / active.binding.job_id
        if pointer.is_file():
            folder = Path(pointer.read_text(encoding="utf-8").strip())
            if not folder.is_absolute() or folder.resolve() != folder:
                raise ValueError("The saved document job folder is not canonical.")
        saved = document_job.recover_document_job(folder, stopping=active)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        return StopFailed(row.current_session, str(error))
    if (isinstance(saved.outcome, astra_work.DocumentJobOutcome) and saved.outcome.cleaned
            and isinstance(saved.launch, astra_work.DocumentJobClient)):
        return Stopped(row.current_session, saved.launch.pid)
    return StopFailed(row.current_session, f"Document job cleanup is pending. Retry `agents stop {row.id}`.")


def _stop_backend(identity: str) -> Literal["claude", "codex", ""]:
    """Read the backend of the retained launch if it is available."""
    try:
        publication = pane_record.publication_for_session(identity)
        return pane_launch.agent_kind(publication.entry) if publication is not None else ""
    except (OSError, ValueError) as error:
        print(f"{identity}: launch record anomaly: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return ""


def _worker_stopped(before: worker_panes.OpenWorker | worker_panes.StoppedWorker, kind: str, *,
                    codex: herdr.CodexConversations | None = None) -> NotRunning | StopFailed:
    """Prove the conversation stopped and check the retained pane."""
    identity = str(before.row.current_session)
    client = herdr.Herdr(herdr.shared_session())
    details = f"pane {before.pane}; foreground processes not read"
    try:
        panes = client.panes()
        closed = not any(pane["pane_id"] == before.pane or pane.get("terminal_id") == before.terminal for pane in panes)
        at_shell = False
        if any(pane["pane_id"] == before.pane and pane.get("terminal_id") == before.terminal for pane in panes):
            activity = client.pane_activity(before.pane)
            at_shell = isinstance(activity, herdr.PaneAtShell)
            details = (f"pane {before.pane}; foreground processes: {', '.join(activity.commands) or 'none'}"
                       if isinstance(activity, herdr.PaneRunning) else f"pane {before.pane}; at its shell")
        if closed or at_shell:
            observed = herdr.read_conversation(identity, kind or _stop_backend(identity), codex=codex)
            if isinstance(observed, herdr.StoppedConversation):
                return NotRunning(identity)
            if isinstance(observed, herdr.UnknownConversation):
                return StopUnproved(identity, observed.reason)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        details += f"; {error}"
    return StopFailed(identity, f"worker stop has no fresh shell or closed-pane proof; {details}")


def _retire_prompt(session_id: str) -> None:
    """Publish only the session id and stop time; any failure is separate from stop or move."""
    try:
        from scripts.production.stall_watch import retire_session_prompt

        retire_session_prompt(session_id)
    except Exception as error:
        print(f"{session_id}: prompt cancellation: {error}", file=sys.stderr)


def stop_grace_seconds() -> float:
    return float(conf.read("shutdown").text("stop_grace_seconds"))


def _move_lookup_deadline(deadline: float = math.inf, *, settings: conf.ConfigRead | None = None) -> float:
    """Limit a move lookup that has no inherited deadline."""
    effective = worker_lifecycle.effective_deadline(deadline)
    if effective != math.inf:
        return effective
    attempt = _move_stop_target.get()
    if settings is None and isinstance(attempt, MoveStopAttempt) and isinstance(attempt.scheduled, ScheduledStop):
        settings = attempt.scheduled.settings
    settings = conf.read("shutdown") if settings is None else settings
    return time.monotonic() + settings.number("start_seconds")


def stop_target(session: str, *, strict: bool = False, follow_copy: bool = False) -> str | SessionNotFound | StopFailed:
    """Resolve the same local target for a stop and its preview."""
    try:
        try:
            record = staff.initial_snapshot()
        except (OSError, ValueError) as error:
            if strict:
                raise
            print(f"{session}: staff anomaly: {error}", file=sys.stderr)
            record = staff.StaffSnapshot(())
        member = record.by_current_session(session) if strict else _stop_staff_row(record, session)
        if member is not None:
            if follow_copy:
                member = staff_session_identity.rebind_copy(member)
            return member.current_session
        registry = None
        if strict:
            live = _strict_move_liveness(session, _move_lookup_deadline())
            if isinstance(live, sessions.SessionLivenessUnknown):
                return StopUnproved(session, live.reason)
            if isinstance(live, sessions.LiveSessionProcess):
                return session
        else:
            registry = sessions.read_registry()
            if any(session == row["sessionId"] for row in sessions.running_sessions(registry=registry)):
                return session
        read_panes = pane_record.read_strict if strict else pane_record.read
        entries = read_panes(herdr.shared_session())
        references = pane_launch.named_references(session, record, entries)
        if strict:
            references.intersection_update({pane_launch.NativeLaunchReference(session)})
        identities: set[str] = set()
        panes = herdr.Herdr(herdr.shared_session()).panes() if references else []
        for reference in references:
            if isinstance(reference, pane_launch.StaffLaunchReference):
                owner = record.by_id(reference.id)
                if owner is not None:
                    identities.add(str(owner.current_session))
                continue
            locations = {pane for pane, entry in entries.items()
                         if pane_launch.launch_reference(entry, record) == reference}
            if any(pane["pane_id"] in locations and pane["session_id"]
                   and pane["session_id"] != reference.session
                   and isinstance(herdr.read_conversation(pane["session_id"]), herdr.LiveConversation) for pane in panes):
                continue
            identities.add(reference.session)
        if len(identities) > 1:
            return StopFailed(session, f"{session}: several tabs match")
        if identities:
            return identities.pop()
        if registry is not None and registry.unreadable:
            return StopUnproved(session, "session registry unreadable")
        return SessionNotFound(session)
    except (OSError, ValueError, herdr_types.HerdrFailure, staff.StaffRefused, staff.StaffNotFound) as error:
        return StopFailed(session, str(error))


def _stop(session: str, kind: str = "", *,
          codex: herdr.CodexConversations | None = None, exact_native: bool = False,
          on_target: Callable[[staff.SessionProcessGeneration], None] | None = None,
          idle_restart: herdr.IdleRestartSource | StopWithoutIdleCheck = StopWithoutIdleCheck.CURRENT) -> StopResult:
    """Signal only the process that proves the current conversation."""
    from scripts.message import codex_daemon, review_hold, send

    identity = session
    last_signal = ""
    signal_pid = 0
    delivery_access = ExitStack()
    release_after_stop = False
    group_lock_error = ""
    attempt = _move_stop_target.get()
    stop_started = monotonic() if isinstance(attempt, MoveStopAttempt) else None
    first_signal: float | None = None

    def confirm_exit() -> None:
        if isinstance(attempt, MoveStopAttempt) and attempt.worker_reads is not None:
            owner = attempt.target.member.owner
            if isinstance(owner, pane_launch.StaffLaunchReference):
                attempt.worker_reads.stopped.add(owner.id)
        if isinstance(attempt, MoveStopAttempt) and first_signal is not None:
            exited = monotonic()
            attempt.step_times[moves.MoveStep.CONFIRMED_EXIT] = exited - first_signal
            if attempt.triggered_at is not None:
                attempt.step_times[moves.MoveStep.TRIGGER_TO_EXIT] = exited - attempt.triggered_at
            attempt.exit_time = ConfirmedExit(exited, sum(attempt.step_times.values()))

    def after_exit(pid: int, deadline: float) -> Stopped | StopUnproved:
        nonlocal release_after_stop
        confirm_exit()
        if kind == "codex":
            with moves.time_step(moves.MoveStep.REGISTRY_READ):
                listed = worker_lifecycle.CODEX_HELD
                waiting = False
                reason = listed
                try:
                    while True:
                        current = herdr.read_conversation(identity, "codex")
                        if isinstance(current, herdr.StoppedConversation):
                            release_after_stop = True
                            return Stopped(identity, pid)
                        reason = current.reason if isinstance(current, herdr.UnknownConversation) else listed
                        remaining = deadline - monotonic()
                        if not daemon_client or remaining <= 0:
                            break
                        if not waiting:
                            delay = worker_lifecycle.CODEX_UNLOAD_SECONDS
                            print(f"Codex keeps the conversation for about {delay} s after its session ends.",
                                  file=worker_lifecycle.stop_progress.get(), flush=True)
                            waiting = True
                        _ = Event().wait(operation_deadline.remaining(min(0.1, remaining)))
                        if monotonic() >= deadline:
                            break
                except TimeoutError:
                    pass
                except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                    reason = str(error)
                return StopUnproved(identity, reason)
        release_after_stop = True
        return Stopped(identity, pid)

    try:
        scheduled = attempt.scheduled if isinstance(attempt, MoveStopAttempt) else UnscheduledStop.NONE
        if isinstance(scheduled, ScheduledStop):
            settings = scheduled.settings
            stop_grace = float(settings.text("stop_grace_seconds"))
        else:
            settings = conf.read("shutdown")
            stop_grace = stop_grace_seconds()
        kill_grace = float(settings.text("kill_grace_seconds"))
        pinned = attempt.target if isinstance(attempt, MoveStopAttempt) else attempt
        source = _profile_stop_source.get()
        rollback = _profile_rollback_target.get()
        if source is not None:
            if not _matches_profile_source(staff.authority_snapshot().by_id(source.id), source, session):
                return StopFailed(session, "the fenced source changed before the stop")
            target = session
        elif exact_native:
            target = session
        elif isinstance(pinned, MoveStopTarget):
            target = (pinned.identity if isinstance(pinned.member.owner, pane_launch.StaffLaunchReference)
                      else stop_target(pinned.identity, strict=True))
        else:
            target = stop_target(session, follow_copy=kind != "codex")
        if isinstance(target, (SessionNotFound, StopFailed)):
            return target
        if isinstance(pinned, MoveStopTarget):
            record = staff.initial_snapshot()
            row = _stop_staff_row(record, session)
            if (target != pinned.identity or
                    (isinstance(pinned.member.owner, pane_launch.StaffLaunchReference)
                     and (row is None or row.id != pinned.member.owner.id or row.current_session != target))
                    or (isinstance(pinned.member.owner, pane_launch.NativeLaunchReference) and row is not None)):
                return StopFailed(target, "the move owner changed before the stop")
        identity = target
        director_batch = review_hold.BatchRecipientKey.director(identity)
        try:
            with moves.time_step(moves.MoveStep.DELIVERY_LOCK_WAIT):
                _ = delivery_access.enter_context(review_hold.pause_lock(
                    staff.StaffId(director_batch.value), timeout=0))
        except OSError as error:
            group_lock_error = send.one_line(str(error))
            if isinstance(idle_restart, herdr.IdleRestartSource):
                return IdleRestartBusy(identity, "A message delivery holds the session")
        kind = kind or _stop_backend(identity)
        observed = herdr.read_conversation(identity, kind, **({"codex": codex} if codex is not None else {}))
        if isinstance(observed, herdr.StoppedConversation):
            if isinstance(pinned, MoveStopTarget) and isinstance(pinned.source, LiveMoveSource):
                return StopFailed(identity, "the move source exited before the stop")
            release_after_stop = True
            return NotRunning(identity)
        if isinstance(observed, herdr.UnknownConversation):
            return StopUnproved(identity, observed.reason)
        if not observed.pids:
            return StopUnproved(identity, "conversation has no unique signal target; no signal sent")
        if len(observed.pids) != 1:
            return StopFailed(identity, "conversation has no unique signal target; no signal sent")
        live = sessions.LiveSessionProcess(observed.pids[0])
        kind = observed.kind
        proved = pane_reader.native_process(live.pid, kind)
        if proved.current_identity != identity:
            return StopFailed(identity, "process runs another conversation; no signal sent")
        started = proved.started
        if on_target is not None and started:
            on_target(staff.SessionProcessGeneration(live.pid, started))
        daemon_client = isinstance(proved.identity, codex_daemon.DaemonThread)
        budget = worker_lifecycle.stop_budget(stop_grace, kill_grace, daemon_client=daemon_client)
        if isinstance(idle_restart, herdr.IdleRestartSource) and (
                identity != idle_restart.identity or (live.pid, started) != (idle_restart.pid, idle_restart.started)):
            return StopFailed(identity, "The source process changed before the stop")
        if isinstance(pinned, MoveStopTarget):
            source = pinned.source
            if not isinstance(source, LiveMoveSource) or (source.pid, source.started) != (live.pid, started):
                return StopFailed(identity, "the move source process changed before the stop; no signal sent")
        if not _same_process(live.pid, started):
            if isinstance(pinned, MoveStopTarget):
                return StopFailed(identity, "the move source exited before the stop")
            release_after_stop = True
            return NotRunning(identity)
        if isinstance(attempt, MoveStopAttempt):
            attempt.record_request()
        with attempt.admission() if isinstance(attempt, MoveStopAttempt) else nullcontext():
            if not herdr.check_native_target(live.pid, kind, proved):
                return StopFailed(identity, "process identity changed; no signal sent")
            shared_claim = False
            if isinstance(attempt, MoveStopAttempt):
                shared_claim = attempt.group_intent is not None and isinstance(attempt.fence, BaseMoveAdmission)
                if not shared_claim:
                    attempt.record_admission()
            member_claim = attempt.claim if isinstance(attempt, MoveStopAttempt) else moves.NoAdmittedMemberMove.NONE
            claim_started = monotonic()
            with moves.claim_lock(shared=True) if shared_claim or isinstance(member_claim, moves.MemberMoveClaim) else nullcontext():
                if isinstance(attempt, MoveStopAttempt) and isinstance(member_claim, moves.MemberMoveClaim):
                    member = staff.StaffId(attempt.target.member.reference)
                    if moves.read_member_move_claims(member).admitted != member_claim:
                        return moves.MoveSuperseded(identity)
                elif rollback is not None:
                    rollback.verify(observed.kind, live.pid, proved)
                if isinstance(attempt, MoveStopAttempt) and (shared_claim or isinstance(member_claim, moves.MemberMoveClaim)):
                    attempt.step_times[moves.MoveStep.CLAIM_LOCK_WAIT] = monotonic() - claim_started
                    if shared_claim:
                        attempt.record_admission(claim_locked=True)
                if isinstance(idle_restart, herdr.IdleRestartSource):
                    try:
                        idle_restart.check_idle()
                    except herdr.IdleRestartBecameBusy as error:
                        return IdleRestartBusy(identity, str(error))
                    idle_restart.end_observations()
                _signal_process(live.pid, signal.SIGTERM)
                first_signal = monotonic()
                read_deadline = min(first_signal + budget, worker_lifecycle.effective_deadline())
            if isinstance(attempt, MoveStopAttempt) and stop_started is not None:
                attempt.step_times[moves.MoveStep.FIRST_SIGNAL] = first_signal - stop_started
                if attempt.triggered_at is not None:
                    attempt.step_times[moves.MoveStep.TRIGGER_TO_SIGNAL] = first_signal - attempt.triggered_at
                if isinstance(scheduled, ScheduledStop):
                    scheduled.signal_or_exit.set()
            last_signal = "SIGTERM"
            signal_pid = live.pid
        deadline = monotonic() + stop_grace
        while _same_process(live.pid, started):
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            _ = Event().wait(operation_deadline.remaining(min(0.1, remaining)))
        else:
            return after_exit(live.pid, read_deadline)
        if _same_process(live.pid, started):
            limit_stops.record(limit_stops.ConfigLimit("shutdown", "stop_grace_seconds"), stop_grace,
                               f"session {identity} (pid {live.pid}) still ran after SIGTERM")
            try:
                if not herdr.check_native_target(live.pid, kind, proved):
                    return StopFailed(identity, "process identity changed; no signal sent")
            except ProcessLookupError:
                return after_exit(live.pid, read_deadline)
            except pane_reader.NativeRegistryUnavailable:
                pass
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                print(f"{identity}: stop identity anomaly after SIGTERM: {error}; waiting for exit", file=sys.stderr)
            else:
                if rollback is not None:
                    rollback.verify(observed.kind, live.pid, proved)
                _signal_process(live.pid, signal.SIGKILL)
                last_signal = "SIGKILL"
            deadline = monotonic() + kill_grace
            while _same_process(live.pid, started):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return StopFailed(identity, f"pid {live.pid} is still running after {last_signal}")
                _ = Event().wait(operation_deadline.remaining(min(0.1, remaining)))
        return after_exit(live.pid, read_deadline)
    except moves.GroupAdmissionClosed as error:
        if str(error) == moves.USER_STOP_REASON:
            return moves.MoveStoppedByUser(identity)
        return StopFailed(identity, str(error))
    except ProcessLookupError:
        if isinstance(attempt, MoveStopAttempt) and not last_signal:
            return StopFailed(identity, "the move source exited before the stop")
        release_after_stop = bool(last_signal)
        confirm_exit()
        return NotRunning(identity)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        reason = str(error)
        if isinstance(error, TimeoutError) and last_signal:
            reason += f"; pid {signal_pid} received {last_signal} and still runs"
        return StopFailed(identity, reason)
    finally:
        with moves.time_step(moves.MoveStep.DIRECTOR_RELEASE) if release_after_stop else nullcontext():
            try:
                if group_lock_error:
                    print(f"director group for {identity}: {group_lock_error}", file=sys.stderr)
                elif release_after_stop:
                    send.release_director_batch_for_lifecycle(identity, stopped=True)
            finally:
                delivery_access.close()


NO_WORKERS_TO_KEEP_RUNNING: frozenset[StaffId] = frozenset()


def stop_unit_workers(unit: StaffId, record: StaffSnapshot, *,
                      codex: herdr.CodexConversations | None = None,
                      keep_running: frozenset[StaffId] = NO_WORKERS_TO_KEEP_RUNNING,
                      failures: dict[StaffId, str] | None = None,
                      report_read_failure: bool = True) -> list[str]:
    """Stop the selected workers concurrently and retain every staff row."""
    from scripts.herdr import worker_panes
    from scripts.agents import restart

    members = [row for row in record.children(unit, "worker") if row.id not in keep_running]
    if not members:
        return []
    try:
        deadline = worker_lifecycle.effective_deadline()
        states = [state for state in worker_panes.observe(unit, record) if state.row.id not in keep_running]
        failed = {item.row.id: item.reason for item in states
                  if isinstance(item, (worker_panes.ProcessUnknownWorker, worker_panes.UncertainWorker))}
        unresolved = [f"{item.row.name}: {failed[item.row.id]}" for item in states if item.row.id in failed]
        live = [item for item in states if isinstance(item, worker_panes.OpenWorker)]
        client = herdr.Herdr(herdr.shared_session())
        shared: StopReadArguments = {"codex": codex} if codex is not None else {}
        with ThreadPoolExecutor(max_workers=max(1, len(live))) as pool:
            futures = [(item, pool.submit(copy_context().run, restart.stop_row, item.row, client,
                deadline=deadline, **shared)) for item in live]
            for item, future in futures:
                if not future.result():
                    unresolved.append(f"{item.row.name}: not proved stopped")
                    failed[item.row.id] = "Could not confirm that the worker stopped"
    except (OSError, ValueError, herdr_types.HerdrFailure, SystemExit) as error:
        reason = " ".join(str(error).splitlines())
        unresolved = [f"{unit}: {reason}"]
        failed = {row.id: reason for row in members}
        if report_read_failure:
            print(f"anomaly: {unresolved[0]}", file=sys.stderr)
    if failures is not None:
        failures.update(failed)
    return unresolved


class ProducerCastMessage(str):
    """Use the cast instruction as the opening message for this resume."""


def resume_arguments(entry: pane_launch.NativePaneLaunch, *,
                     configuration: models_registry.LaunchModelConfiguration | None = None,
                     mode: staff.CodeMode | staff.NoCodeMode | pane_record.ResumeModeSource = pane_record.ResumeModeSource.SAVED
                     ) -> list[str]:
    names = _resume_names.get()
    if isinstance(names, LaunchNamesNotRead):
        names = LaunchNames.read()
    row = names.tab_record.by_member_reference(pane_launch.reference_id(entry))
    current = names.resume(entry)
    if row is not None and base_kind(row.kind) == "producer":
        restart = cast(RowStarter, cast(object, import_module("scripts.agents.restart")))
        return restart.producer_resume(row, current, configuration=configuration, mode=mode)[2]
    return pane_record.resume_arguments(current, record=names.tab_record, configuration=configuration, mode=mode)


def _pane_environment(tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch
                      ) -> tuple[list[str], dict[str, str], staff.CodeMode | staff.NoCodeMode]:
    """Read the pane environment and remove inherited launch proofs."""
    client = herdr.Herdr(herdr.shared_session())
    pane = next((pane for pane in client.panes() if pane["pane_id"] == tab.pane_id), None)
    if pane is None:
        raise herdr_types.HerdrFailure(f"no pane {tab.pane_id!r}")
    unset = ["HERDR_TAB_ID", "STAFF_ID", "STAFF_OPERATION_FD", "PYTHONUNBUFFERED", "REFUSAL_WATCH_INVENTORY",
             *sorted(key for key in os.environ.keys() | entry["environment"].keys() if key.startswith("STAFF_ROW_FD_"))]
    environment = {key: value for key, value in entry["environment"].items() if key not in unset}
    mode: staff.CodeMode | staff.NoCodeMode = staff.NoCodeMode()
    if pane_launch.saved_kind(entry) == "claude":
        names = _resume_names.get()
        record = (LaunchNames.read() if isinstance(names, LaunchNamesNotRead) else names).tab_record
        with moves.time_step(moves.MoveStep.CODE_MODE):
            mode = pane_record.claude_resume_mode(entry, record)
        environment = code_mode.launch_environment(mode, environment)
        if isinstance(mode, staff.NoCodeMode):
            unset.append(code_mode.CODE_MODE_ENV)
    implicit = pane_launch.implicit_claude_home(entry)
    if isinstance(implicit, pane_launch.ImplicitClaudeHome):
        unset.append("CLAUDE_CONFIG_DIR")
        environment = implicit.environment(environment)
    environment = {**environment, "HERDR_PANE_ID": tab.pane_id,
                   "HERDR_WORKSPACE_ID": pane["workspace_id"], "RELAUNCH_PROMPT_DELIVERY": "pane"}
    return unset, environment, mode


def _launch_home(entry: pane_launch.NativePaneLaunch) -> staff.SessionHome:
    """Use the selected launch environment, retained home, or normal account."""
    kind = pane_launch.saved_kind(entry)
    directory = entry["environment"].get("CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR", "")
    home = staff.SessionHome(Path(directory)) if directory else pane_launch.config_home(entry)
    if isinstance(home, staff.HomeUnknown):
        print(f"anomaly: {entry['session_id']}: session home is unknown; select the normal account", file=sys.stderr)
        selected = member_account.resume_account(kind)
        return staff.SessionHome(selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home)
    return home


def _pane_command(tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch, account: str, *,
                  configuration: models_registry.LaunchModelConfiguration | None = None) -> list[str]:
    """Build the account command for a shell in another pane."""
    unset, environment, mode = _pane_environment(tab, entry)
    kind = pane_launch.saved_kind(entry)
    implicit = pane_launch.implicit_claude_home(entry)
    if kind == "claude":
        if isinstance(mode, staff.CodeMode):
            settings_environment = environment.copy()
            if account == "claude":
                _ = settings_environment.pop("CLAUDE_CONFIG_DIR", None)
            elif not settings_environment.get("CLAUDE_CONFIG_DIR") and not isinstance(implicit, pane_launch.ImplicitClaudeHome):
                settings_environment["CLAUDE_CONFIG_DIR"] = str(_launch_home(entry).path)
            with moves.time_step(moves.MoveStep.CODE_MODE):
                code_mode.ensure_launch(settings_environment)
    program = [sys.executable, str(SCRIPTS / "accounts/accounts.py"), "exec", account]
    if kind == "claude" and configuration is None:
        configuration = models_registry.optional_launch_snapshot()
    arguments = resume_arguments(entry, configuration=configuration, mode=mode)
    if kind == "codex":
        command = member_launch.codex_command(arguments, operation="interactive", trust_folder=entry["cwd"], environment=environment,
            codex_home=environment.get("CODEX_HOME") or _launch_home(entry).path)
        environment, arguments = command.environment, command.arguments
        binary = agent_program.resolve_program(kind, environment={**os.environ, **environment})
        program = [sys.executable, str(SCRIPTS / "accounts/accounts.py"), "exec-prepared", kind, binary]
    if configuration is not None:
        environment = configuration.environment(environment)
    return ["env", *(argument for key in unset for argument in ("-u", key)),
            *(f"{key}={value}" for key, value in environment.items()),
            "sh", "-c", 'cd -- "$1" && shift && exec "$@"', "resume", entry["cwd"],
            *program, *arguments]


def _exec_in_own_pane(tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch,
                      account: str, message: str, *,
                      configuration: models_registry.LaunchModelConfiguration | None = None) -> Never:
    """Replace the foreground command with the saved account launch."""
    kind = pane_launch.saved_kind(entry)
    environment = accounts.launch_shell_environment(Path(entry["cwd"]))
    unset, pane_environment, mode = _pane_environment(tab, entry)
    environment.update(pane_environment)
    for key in unset:
        _ = environment.pop(key, None)
    implicit = pane_launch.implicit_claude_home(entry)
    if kind == "claude":
        if isinstance(implicit, pane_launch.ImplicitClaudeHome):
            _ = environment.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        else:
            prepared = accounts.prepare_claude_launch(account, resume=True)
            for key in prepared.remove:
                _ = environment.pop(key, None)
            environment.update(prepared.variables)
        environment = code_mode.launch_environment(mode, environment)
        code_mode.ensure_launch(environment)
    else:
        environment = member_launch.codex_command(environment=environment,
            codex_home=environment.get("CODEX_HOME") or _launch_home(entry).path).environment
    program = agent_program.resolve_program(kind, environment=environment)
    if kind == "claude" and configuration is None:
        configuration = models_registry.optional_launch_snapshot()
    arguments = resume_arguments(entry, configuration=configuration, mode=mode)
    if configuration is not None:
        arguments = models_registry.claude_arguments(arguments, configuration.environment(environment))
    command = (member_launch.codex_command(arguments, operation="interactive", program=program, trust_folder=entry["cwd"]).argv
               if kind == "codex" else [program, *arguments])
    os.chdir(entry["cwd"])
    record = staff.initial_snapshot()
    row = record.by_member_reference(entry["session_id"])
    if message and (kind == "claude" or (
            row is not None and base_kind(row.kind) in ("unit", "showrunner") and isinstance(row.paused, staff.Paused))):
        command.append(message)
    if row is not None and isinstance(row.exited, staff.Exited):
        _ = staff.resume(str(row.id))
    selected_home = (staff.SessionHome(implicit.config_dir) if isinstance(implicit, pane_launch.ImplicitClaudeHome)
                     else staff.SessionHome(Path(environment["CODEX_HOME" if kind == "codex" else "CLAUDE_CONFIG_DIR"]).absolute()))
    if row is not None and row.home != selected_home:
        try:
            _ = staff.set_home(row.id, selected_home)
        except (staff.StaffUnreadable, staff.StaffNotFound) as error:
            print(f"anomaly: {row.id}: pane home is unavailable: {error}", file=sys.stderr)
    try:
        child_env = staff.child_environment(environment)
        member = session_folder.member_for(row, record) if row is not None else session_folder.FolderOwner.UNSTAFFED
        agent_scope.apply_current()
        raise SystemExit(accounts.exec_prepared_agent(kind, program, command[1:], child_env, member=member))
    except (OSError, accounts.AccountsError) as error:
        if row is not None and row.home != selected_home and isinstance(row.home, staff.SessionHome):
            _ = staff.set_home(row.id, row.home)
        if row is not None and isinstance(row.exited, staff.Exited):
            _ = staff.set_hold(str(row.id), row.exited)
        if isinstance(error, accounts.AccountsError) and isinstance(error.__cause__, OSError):
            raise error.__cause__ from None
        raise


def wait_for_native_session(client: herdr.Herdr, pane: str, deadline: float, *, kind: Literal["claude", "codex"]) -> str:
    """Wait for the pane to expose its native identity within the start deadline."""
    while True:
        try:
            return client.native_session(pane, kind, operation_deadline.remaining(max(0.001, deadline - monotonic())))
        except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise
            time.sleep(operation_deadline.remaining(min(0.5, remaining)))


def _fresh_session_liveness(identity: str, deadline: float
                            ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
    """Check a new registry read and retain evidence from a partial scan."""
    try:
        registry = sessions.read_registry(for_session=identity, deadline=deadline)
    except session_records.RegistryReadExpired as error:
        registry = error.registry
        if not registry.entries:
            return sessions.SessionLivenessUnknown(str(error), registry.unreadable)
    return sessions.session_liveness(identity, registry=registry, deadline=deadline)


def _strict_move_liveness(identity: str, deadline: float
                          ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
    """Retry an incomplete registry scan and scan once after the deadline."""
    delay = sessions.retry_policy().registry_delay_seconds
    while True:
        if monotonic() >= deadline:
            return session_records.session_liveness_once(identity, process_deadline=deadline + delay)
        live = session_records.session_liveness_once(identity, registry_deadline=deadline)
        if not isinstance(live, sessions.SessionLivenessUnknown):
            return live
        remaining = deadline - monotonic()
        if remaining <= 0:
            continue
        if not live.unreadable_registry:
            return live
        time.sleep(min(delay, remaining))


def _resume_liveness(identity: str, *, deadline: float = math.inf,
                     process: sessions.LiveSessionProcess | ResumeProcessUnproved = _RESUME_PROCESS_UNPROVED
                     ) -> sessions.LiveSessionProcess | sessions.SessionNotLive | sessions.SessionLivenessUnknown:
    """Retry an incomplete registry read and read once at the deadline."""
    effective = worker_lifecycle.effective_deadline(deadline)
    final_read = monotonic() >= effective
    if isinstance(process, sessions.LiveSessionProcess):
        live = session_records.session_liveness_at_process(identity, process, deadline=effective)
    elif final_read:
        return _strict_move_liveness(identity, effective)
    elif (source := _move_panes.get()) is not None:
        live = source.session_liveness(identity)
    else:
        live = (sessions.session_liveness(identity) if deadline == math.inf
                else sessions.session_liveness(identity, deadline=deadline))
    if (final_read or not isinstance(live, sessions.SessionLivenessUnknown)
            or (not live.unreadable_registry and monotonic() < effective)):
        return live
    delay = sessions.retry_policy().registry_delay_seconds
    while True:
        remaining = effective - monotonic()
        if remaining > 0:
            time.sleep(min(delay, remaining))
        final_read = monotonic() >= effective
        try:
            if isinstance(process, sessions.LiveSessionProcess):
                observed = session_records.session_liveness_at_process(identity, process, deadline=effective)
            elif final_read:
                observed = session_records.session_liveness_once(identity, process_deadline=effective + delay)
            else:
                observed = _fresh_session_liveness(identity, effective)
        except TimeoutError:
            if not final_read and monotonic() >= effective:
                continue
            return live
        if (final_read or effective == math.inf or not isinstance(observed, sessions.SessionLivenessUnknown)
                or (not observed.unreadable_registry and monotonic() < effective)):
            return observed
        live = observed


def complete_late_resumes() -> None:
    moves.complete_late_resumes(_deliver_move_prompt)


def _deliver_move_prompt(identity: str, message: str) -> moves.MoveResumeMessage:
    """Send the resume message once through the relay when Herdr cannot confirm submission."""
    from scripts.message import mailbox_guard, send

    address = f"session:{identity}"
    sender = "shutdown"
    summary = "account move resume"
    acceptance = send.MovePromptAcceptance()

    try:
        operation_deadline.check()
        options = send.parse(session_send.send_arguments(
            "--here", "--to", address, "--from", sender, "--summary", summary, "--text", message, urgent=False))
        timeout = operation_deadline.remaining(options.timeout)
        result = send.send(options._replace(timeout=timeout, acceptance=acceptance))
    except send.RecipientResolutionFailed as error:
        result = send.Result("failed", error.reason)
    except SystemExit as error:
        result = send.Result("failed", f"send.py exited with status {error.code}")
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        result = send.Result("failed", str(error))
    if result.outcome == "sent":
        return moves.MoveResumeMessage.SENT
    if result.outcome in ("queued", "kept"):
        print(f"{identity}: prompt anomaly: resume message {result.outcome}: {result.detail}", file=sys.stderr)
        return moves.MoveResumeMessage.QUEUED
    reason = result.detail
    if not isinstance(result, send.RecipientNotReached) and (
            acceptance.may_have_started or result.outcome not in ("failed", "refused", "absent", "closed")
            or isinstance(result, (send.UncertainRelayDelivery, send.UncertainBatchDelivery, send.WorkerMessageUnconfirmed))):
        print(f"{identity}: prompt anomaly: resume message relay failed: {reason}", file=sys.stderr)
        return moves.MoveResumeMessage.UNCONFIRMED
    try:
        mailbox_guard.require_old_mailbox(address)
    except mailbox_guard.MailboxNotOwned:
        # No queue of send.py can hold the message. The move record keeps the command.
        print(f"{identity}: prompt anomaly: resume message not sent: {reason}", file=sys.stderr)
        return moves.MoveResumeMessage.UNCONFIRMED
    try:
        stamp = send.sender_stamp()
    except (OSError, ValueError, staff.StaffRefused, subprocess.SubprocessError):
        stamp = send.UnavailableSender()
    try:
        saved = send.Message(address, sender, summary, message, None, stamp=stamp, sent_header="")
        send.enqueue(saved, reason, send.now(), membership=staff.StaffSnapshot(()),
                     mailbox=send.ConversationRecipient(send.machine(), identity))
    except (OSError, ValueError, staff.StaffRefused) as error:
        reason = str(error)
    else:
        print(f"{identity}: prompt anomaly: resume message queued: {reason}", file=sys.stderr)
        return moves.MoveResumeMessage.QUEUED
    print(f"{identity}: prompt anomaly: resume message relay failed: {reason}", file=sys.stderr)

    return moves.MoveResumeMessage.UNCONFIRMED


@final
class MoveLaunchClient(herdr.Herdr):
    """Time the fresh shell proof and command submission."""

    def __init__(self, session: str, attempt: MoveStopAttempt, proof_started: float) -> None:
        super().__init__(session)
        self.attempt = attempt
        self.proof_started = proof_started

    @override
    def run(self, *arguments: str, deadline: float = math.inf) -> str:
        if arguments[:2] != ("pane", "run"):
            return super().run(*arguments, deadline=deadline)
        submitted = monotonic()
        self.attempt.command_tick = submitted
        self.attempt.command_at = datetime.now(timezone.utc)
        times = self.attempt.step_times
        times[moves.MoveStep.PANE_PROOF] = submitted - self.proof_started
        if isinstance(exit_time := self.attempt.exit_time, ConfirmedExit):
            # Only the preparation steps have accrued since exit. Add the total after the snapshot.
            elapsed = submitted - exit_time.tick
            named = sum(times.values()) - exit_time.step_seconds
            times[moves.MoveStep.EXIT_TO_SUBMIT] = elapsed
            times[moves.MoveStep.EXIT_TO_SUBMIT_GAP] = max(0.0, elapsed - named)
        try:
            return super().run(*arguments, deadline=deadline)
        finally:
            self.attempt.step_times[moves.MoveStep.COMMAND_SUBMIT] = monotonic() - submitted


def _move_launch_client(session: str, attempt: MoveStopAttempt, began: float) -> herdr.Herdr:
    return MoveLaunchClient(session, attempt, began)


class MoveRegistrationTimeout(Exception):
    """Keep the pane open when a move cannot confirm registration."""


class RegistrationUnconfirmed(ResumeFailed):
    """The move still needs registration proof."""


def _move_foreground(client: herdr.Herdr, pane: str, deadline: float
                     ) -> pane_reader.ForegroundPaneAgent | pane_reader.ObservedEmpty | pane_reader.UnknownPaneOwner:
    place = herdr.HerdrPlace(client.session, pane)
    try:
        with herdr.process_action():
            result = client.result("pane", "process-info", "--pane", pane, deadline=deadline)
            return pane_reader.pane_foreground(place, pane_reader.json_object(result.get("process_info"), "move pane"))
    except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure) as error:
        return pane_reader.UnknownPaneOwner(place, str(error))


def _save_late_resume(move: MoveResume, identity: str, message: str) -> None:
    attempt = move.attempt
    if message and attempt is not None and isinstance(attempt.request, PreparedMoveRequest):
        attempt.late_resume = moves.LateResume(identity, attempt.request.journal["move_id"], message)


def _wait_for_move_registration(client: herdr.Herdr, pane: str, identity: str, account: str, message: str,
                                move: MoveResume, settings: conf.ConfigRead, returned: float, deadline: float
                                ) -> sessions.LiveSessionProcess | sessions.SessionNotLive:
    interval = settings.number("resume_check_interval_seconds")
    next_check = -math.inf
    running = False
    while monotonic() < deadline:
        if monotonic() >= next_check:
            foreground = _move_foreground(client, pane, deadline)
            if isinstance(foreground, pane_reader.ObservedEmpty):
                return sessions.SessionNotLive()
            running = isinstance(foreground, (pane_reader.ProvedClaudeForeground, pane_reader.ClaudePaneWithoutArgv))
            next_check = monotonic() + interval
        if monotonic() >= deadline:
            break
        live = _resume_liveness(identity, deadline=min(next_check, deadline))
        if isinstance(live, sessions.LiveSessionProcess):
            return live
        remaining = min(next_check, deadline) - monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))

    attempt = move.attempt
    name = (attempt.target.member.name or identity) if attempt is not None else identity
    _save_late_resume(move, identity, message)
    status = f"Claude runs on {account}" if running else f"Cannot confirm whether Claude runs on {account}"
    command = shlex.join(["herdr", "--session", client.session, "pane", "read", pane, "--source", "visible"])
    raise MoveRegistrationTimeout(
        f"{name}: {status}. The session did not register within {max(0.0, deadline - returned):g} s. Run {command}")


def _start_delivery(opening: Callable[[], moves.MoveResumeMessage]) -> Future[moves.MoveResumeMessage]:
    """Deliver the resume message beside the check for the first answer."""
    deadline = worker_lifecycle.effective_deadline()

    def deliver() -> moves.MoveResumeMessage:
        with operation_deadline.within(deadline):
            return opening()

    pool = ThreadPoolExecutor(max_workers=1)
    delivery = pool.submit(copy_context().run, deliver)
    pool.shutdown(wait=False)
    return delivery


def _answer_before_delivery(delivery: Future[moves.MoveResumeMessage], turn: MoveTurn) -> MoveTurn | None:
    """Return the answered turn when another message starts the session before the resume message arrives."""
    while not wait((delivery,), timeout=1.0).done:
        try:
            if turn.answered_or_compacting():
                return replace(turn, submitted_at=monotonic())
        except (OSError, ValueError):
            _ = wait((delivery,))  # The check after delivery reports the error.
    return None


def _start_session(tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch, account: str, message: str, *,
                   configuration: models_registry.LaunchModelConfiguration | None = None) -> sessions.LiveSessionProcess:
    """Run the account command in the session's own pane, with one resume message."""
    move = _move_resume.get()
    attempt = move.attempt if isinstance(move, MoveResume) and move.independent_unit else None
    with moves.time_step(moves.MoveStep.COMMAND_BUILD, exclude=(moves.MoveStep.CODE_MODE,)):
        command = _pane_command(tab, entry, account, configuration=configuration)
    with moves.time_step(moves.MoveStep.SHUTDOWN_CONFIG_READ):
        settings = conf.read("shutdown")
        start_seconds = settings.number("start_seconds")
        limit = settings.number("resume_check_seconds") if isinstance(move, MoveResume) else start_seconds
        _ = settings.number("stay_seconds")
        move_prompt = bool(message) and isinstance(_move_resume.get(), MoveResume)
        prompt_limit = "opening_prompt_seconds" if move_prompt else "start_seconds"
        prompt_seconds = settings.number(prompt_limit) if move_prompt else start_seconds
    with moves.time_step(moves.MoveStep.TRANSCRIPT_OFFSETS):
        home = str(_launch_home(entry).path)
        transcript = herdr.SessionTranscript(Path(home), entry["session_id"])
        cursor: herdr.TranscriptCursor | herdr.UnspecifiedPromptTranscript = herdr.UnspecifiedPromptTranscript()
        if message:
            cursor = herdr.TranscriptCursor(transcript, datetime.now(timezone.utc))
            cursor.skip_existing_turns()
    launched_at = datetime.now(timezone.utc)
    if isinstance(cursor, herdr.TranscriptCursor):
        cursor.since = launched_at
    operation_deadline.check()
    began = monotonic()
    session = herdr.shared_session()
    timing = move.attempt if isinstance(move, MoveResume) else None
    client = _move_launch_client(session, timing, began) if timing is not None else herdr.Herdr(session)
    client.run_in_pane(tab.pane_id, herdr.AgentLaunchCommand(command))
    returned = monotonic()
    registration_deadline = worker_lifecycle.effective_deadline(returned + limit)
    deadline = min(returned + start_seconds, registration_deadline)
    live = sessions.SessionNotLive()
    while monotonic() < deadline:
        live = _resume_liveness(entry["session_id"], deadline=deadline)
        if isinstance(live, sessions.LiveSessionProcess):
            break
        if isinstance(live, sessions.SessionLivenessUnknown) and not isinstance(move, MoveResume):
            raise herdr_types.HerdrFailure(live.reason)
        remaining = deadline - monotonic()
        if remaining > 0:
            time.sleep(min(0.5, remaining))
    if isinstance(move, MoveResume) and not isinstance(live, sessions.LiveSessionProcess):
        live = _wait_for_move_registration(client, tab.pane_id, entry["session_id"], account, message,
                                           move, settings, returned, registration_deadline)
    if not isinstance(live, sessions.LiveSessionProcess):
        limit_stops.record(limit_stops.ConfigLimit("shutdown", "start_seconds"), start_seconds,
                           f"resume of session {entry['session_id']}: never started")
        if isinstance(move, MoveResume):
            _save_late_resume(move, entry["session_id"], message)
        raise herdr_types.HerdrFailure("never started")
    if attempt is not None:
        attempt.launched = live
        attempt.launch_pane = tab.pane_id
        submitted = attempt.command_tick if attempt.command_tick is not None else began
        attempt.step_times[moves.MoveStep.NATIVE_PROOF] = monotonic() - submitted
    if not message:
        return live

    def deliver() -> moves.MoveResumeMessage:
        try:
            return _send_opening_message(client, tab, entry["session_id"], message, transcript, cursor, launched_at,
                                         deadline, prompt_limit, prompt_seconds, move_prompt)
        finally:
            if isinstance(move, MoveResume) and move.attempt is not None and isinstance(cursor, herdr.TranscriptCursor):
                move.attempt.turn = MoveTurn(cursor, live, monotonic())

    if attempt is not None:
        attempt.opening = deliver
        if isinstance(cursor, herdr.TranscriptCursor):
            attempt.opening_turn = MoveTurn(
                herdr.TranscriptCursor(transcript, cursor.since, dict(cursor.offsets), dict(cursor.sizes)), live, monotonic())
        attempt.resume_command = _resume_send_command(entry["session_id"], message)
    else:
        _ = deliver()
    return live


def _resume_send_command(identity: str, message: str) -> str:
    return session_send.installed_sender_command("--here", "--to", f"session:{identity}", "--from", "shutdown",
                                                 "--summary", "account move resume", "--text", message, urgent=False)


def _send_opening_message(client: herdr.Herdr, tab: herdr.TabSession, expected: str, message: str,
                          transcript: herdr.SessionTranscript,
                          cursor: herdr.TranscriptCursor | herdr.UnspecifiedPromptTranscript,
                          launched_at: datetime, deadline: float, prompt_limit: str, prompt_seconds: float,
                          move_prompt: bool) -> moves.MoveResumeMessage:
    began = monotonic()
    prompt_deadline = worker_lifecycle.effective_deadline(began + prompt_seconds) if move_prompt else deadline
    try:
        identity = wait_for_native_session(client, tab.pane_id, prompt_deadline, kind="claude")
    except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure) as error:
        if move_prompt:
            return _deliver_move_prompt(expected, message)
        print(f"{expected}: prompt identity anomaly: {error}", file=sys.stderr)
        return moves.MoveResumeMessage.UNCONFIRMED
    if identity != expected:
        if move_prompt:
            return _deliver_move_prompt(expected, message)
        print(f"{expected}: prompt identity anomaly: observed {identity}", file=sys.stderr)
        return moves.MoveResumeMessage.UNCONFIRMED
    opening = herdr.OpeningPrompt(message, transcript, cursor=cursor)
    if move_prompt:
        budget = max(0.0, prompt_deadline - began)
        allowed = max(0.0, prompt_deadline - monotonic())
    else:
        budget = allowed = operation_deadline.remaining(prompt_seconds)
        began = monotonic()
    outcome = (client.submit_opening_prompt(tab.pane_id, opening, launched_at, int(allowed * 1000)) if allowed > 0
               else herdr.PromptNotSubmitted("opening prompt deadline elapsed", state="not_sent"))
    if isinstance(outcome, herdr.PromptNotSubmitted):
        limit_stops.record_spent(limit_stops.ConfigLimit("shutdown", prompt_limit), prompt_seconds, budget,
                                 monotonic() - began, f"resume message to session {identity}: not confirmed")
        if move_prompt:
            return _deliver_move_prompt(identity, message)
        print(f"{identity}: prompt anomaly: {outcome.reason}", file=sys.stderr)
        return moves.MoveResumeMessage.UNCONFIRMED
    return moves.MoveResumeMessage.SENT


def _observed_account(up: ClaudeUp, pid: int, started: str | None,
                      capture_generation: bool) -> ClaudeUp | LiveMoveSource | ResumeFailed:
    if not capture_generation:
        return up
    if not started or started != sessions.process_start(pid):
        role = "destination" if isinstance(_move_resume.get(), MoveResume) else "source"
        return LiveAccountUnproved(up.session_id, f"the {role} process changed during the account read")
    return LiveMoveSource(up, pid, started)


def _codex_running_on_account(identity: str, pane_id: str, pid: int,
                              capture_generation: bool) -> ClaudeUp | LiveMoveSource | ResumeFailed:
    """Read one process that the conversation reader proves hosts this thread."""
    started = sessions.process_start(pid) if capture_generation else None
    setting = account_reader.process_codex_home(pid)
    if isinstance(setting, account_reader.ProcessEnvironmentUnread):
        return LiveAccountUnproved(identity, setting.reason)
    home = setting.home if isinstance(setting, account_reader.ProcessCodexHome) else Path.home() / ".codex"
    up = ClaudeUp(identity, pane_id, accounts.codex_home_label(home), start_state=ClaudeStartState.ALREADY_RUNNING, pid=pid)
    return _observed_account(up, pid, started, capture_generation)


@overload
def running_on_account(identity: str, pane_id: str, *, kind: str = "claude", capture_generation: Literal[True]
                       ) -> LiveMoveSource | ResumeFailed | sessions.SessionNotLive: ...


@overload
def running_on_account(identity: str, pane_id: str, *, kind: str = "claude", capture_generation: Literal[False] = False
                       ) -> ClaudeUp | ResumeFailed | sessions.SessionNotLive: ...


def running_on_account(identity: str, pane_id: str, *, kind: str = "claude", capture_generation: bool = False
                       ) -> ClaudeUp | LiveMoveSource | ResumeFailed | sessions.SessionNotLive:
    """Keep a running conversation on its current account."""
    if kind == "codex":
        observed = herdr.read_conversation(identity, "codex")
        if isinstance(observed, herdr.StoppedConversation):
            return sessions.SessionNotLive()
        if isinstance(observed, herdr.UnknownConversation):
            if not capture_generation:
                herdr.conversation_note(observed)
            client = herdr.Herdr(herdr.shared_session())
            failure = ""
            try:
                for pane in client.panes():
                    if pane["session_id"] != identity and pane["pane_id"] != pane_id:
                        continue
                    candidate = pane["pane_id"]
                    herdr.forget_pane_evidence(client.session, candidate)
                    try:
                        info = client.result("pane", "process-info", "--pane", candidate).get("process_info")
                        owner = herdr.foreground_pane_conversation(info, pane)
                    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                        failure = str(error)
                        continue
                    if isinstance(owner, pane_launch.ProvedPaneConversation) and owner.kind == "codex" and owner.identity == identity:
                        return _codex_running_on_account(identity, candidate, owner.pid, capture_generation)
                    if pane["session_id"] == identity:
                        failure = f"pane {candidate}: cannot prove the reported Codex owner"
            except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError) as error:
                failure = str(error)
            if capture_generation:
                return ResumeFailed(identity, observed.reason)
            if failure or not observed.shared_codex:
                return ResumeFailed(identity, failure or observed.reason)
            return sessions.SessionNotLive()
        if not observed.pids:
            return ResumeFailed(identity, "live Codex thread has no process account proof")
        return _codex_running_on_account(identity, pane_id, observed.pids[0], capture_generation)
    live = _resume_liveness(identity)
    if isinstance(live, sessions.SessionNotLive):
        return live
    if isinstance(live, sessions.SessionLivenessUnknown):
        return ResumeFailed(identity, live.reason)

    return _claude_live_account(identity, pane_id, live, capture_generation=capture_generation)


@overload
def _claude_live_account(identity: str, pane_id: str, live: sessions.LiveSessionProcess, *,
                         capture_generation: Literal[True]) -> LiveMoveSource | ResumeFailed: ...


@overload
def _claude_live_account(identity: str, pane_id: str, live: sessions.LiveSessionProcess, *,
                         capture_generation: bool) -> ClaudeUp | LiveMoveSource | ResumeFailed: ...


def _claude_live_account(identity: str, pane_id: str, live: sessions.LiveSessionProcess, *,
                         capture_generation: bool) -> ClaudeUp | LiveMoveSource | ResumeFailed:
    started = (live.started if isinstance(live.started, str) else sessions.process_start(live.pid)) if capture_generation else None
    label = "unknown account"
    try:
        setting = account_reader.process_account_directory(account_reader.process_config_dir(live.pid))
        if isinstance(setting, account_reader.ConfiguredClaudeFolder):
            label = accounts.claude_config_label(setting.path)
    except (OSError, ValueError) as error:
        if capture_generation:
            if isinstance(_move_resume.get(), MoveResume):
                return LiveAccountUnproved(identity, "the destination process account is unreadable")
            return LiveAccountUnproved(identity, "live process account is unreadable")
        print(f"{identity}: account anomaly: {error}", file=sys.stderr)
    up = ClaudeUp(identity, pane_id, label, start_state=ClaudeStartState.ALREADY_RUNNING, pid=live.pid)
    if isinstance(move := _move_resume.get(), MoveResume):
        move.process = live
    return _observed_account(up, live.pid, started, capture_generation)


def _nearby_resume_names(reference: str, names: LaunchNames) -> list[str]:
    """Select close names from local units and showrunners."""
    machine = remote.local_machine()
    return sorted({row.name for row in names.tab_record.rows
                   if row.kind in {"unit", "showrunner"} and member_machine(row) == machine
                   and reference.casefold() in row.name.casefold()})[:5]


def resume(session: str, *, why: str = "resumed by name", to: str | None = None, requester: str = "",
           keep_workers: bool = False,
           client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW) -> ResumeResult:
    """Resume the director alone when keep_workers is true."""
    with ExitStack() as locks:
        try:
            with moves.time_step(moves.MoveStep.REBOOT_LOCK_WAIT):
                locks.enter_context(herdr.reboot_lock())
            with moves.time_step(moves.MoveStep.SHUTDOWN_CONFIG_READ):
                settings = conf.read("shutdown")
                for key in ("start_seconds", "stay_seconds"):
                    _ = settings.number(key)
        except (conf.Unusable, herdr.RebootLockBusy) as error:
            return ResumeFailed(session, str(error))
        with moves.time_step(moves.MoveStep.RESUME_ROW_LOCK_WAIT):
            _ = locks.enter_context(staff.row_operation(session))
        return _resume(session, why=why, to=to, requester=requester, keep_workers=keep_workers, client=client)


@dataclass(frozen=True)
class StoppedOnPurpose:
    name: str


@dataclass(frozen=True)
class WaitingForQuota:
    name: str
    reason: str


def _stopped_without_quota(row: StaffRow) -> accounts.ExhaustedAccount | accounts.AccountHasQuota:
    """Read the start account of a producer that has no live session."""
    exhausted = accounts.exhausted_start_account(row.id, datetime.now(timezone.utc))
    if isinstance(exhausted, accounts.AccountHasQuota):
        return exhausted
    kind = _producer_current_kind(row, None)
    if isinstance(kind, str) and isinstance(herdr.read_conversation(row.current_session, kind), herdr.StoppedConversation):
        return exhausted
    return accounts.AccountHasQuota()


def resume_for_upkeep(identity: StaffId) -> ResumeResult | StoppedOnPurpose | WaitingForQuota | None:
    """Check for a restart, an exit hold or an account with no quota under the row lock."""
    with staff.row_operation(identity):
        if shutdown_record.active():
            return None
        row = staff.initial_snapshot().rows_by_id.get(identity)
        if row is None or base_kind(row.kind) != "producer":
            return SessionNotFound(identity)
        if isinstance(row.exited, staff.Exited) or isinstance(row.paused, staff.Paused):
            return StoppedOnPurpose(row.name)
        exhausted = _stopped_without_quota(row)
        if isinstance(exhausted, accounts.AccountHasQuota):
            return resume(identity)
    _ = send_restart_failure(row.current_session, shutdown_failures.RestartFailureNotice(
        account=exhausted.label, generation="", session=row.name, reference=row.name, cause=exhausted.reason))
    return WaitingForQuota(row.name, exhausted.reason)


def resend_producer_opening(name: str, *, to: str = "") -> ResumeResult:
    """Try one explicit resend to the producer's existing reserved pane."""
    return _locked_first_producer_resume(ProducerFirstStart(name, producer_folder(name)), to=to, resend_opening=True)


def _codex_name_ids(name: str) -> list[str]:
    """Accept an explicit native ID without reading Codex display names."""
    try:
        _ = staff.native_id(name)
        return [name]
    except staff.StaffRefused:
        return []


def _unrecorded_codex_launch(identity: str) -> pane_record.PaneLaunch | SessionNotFound:
    """Read the native resume arguments and the folder from the rollout metadata."""
    path = next(iter(transcript_paths(agent_accounts.codex_home() / "sessions", f"**/rollout-*{identity}.jsonl")), None)
    if path is None:
        return SessionNotFound(identity)
    restart = cast(RowStarter, cast(object, import_module("scripts.agents.restart")))
    try:
        kind, environment, arguments = restart.session_launch(identity, identity)
    except OSError:
        return SessionNotFound(identity)
    if kind != "codex":
        return SessionNotFound(identity)
    with open_transcript(path) as stream, TextIOWrapper(stream, encoding="utf-8") as transcript:
        meta = pane_reader.json_object(cast(object, json.loads(transcript.readline())), "Codex rollout metadata")
    folder = pane_reader.json_text(pane_reader.json_object(meta.get("payload"), "Codex session metadata").get("cwd"), "Codex rollout cwd")
    command = member_launch.codex_command(arguments, environment=environment)
    return pane_record.launch("", identity, folder, command.environment, command.argv, kind=kind)


def _resume(session: str, *, why: str = "resumed by name", to: str | None = None, requester: str = "",
            keep_workers: bool = False,
            client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW) -> ResumeResult:
    move = _move_resume.get()
    saved_names = move.attempt.names if isinstance(move, MoveResume) and move.attempt is not None else None
    names = saved_names
    if names is None:
        with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
            names = LaunchNames.read()
    result = _resume_from_names(session, names, why=why, to=to, requester=requester, keep_workers=keep_workers, client=client)
    if isinstance(result, ClaudeUp) and not keep_workers:
        members = [row for row in names.tab_record.rows
                   if row.current_session in (result.session_id, session) or row.id == session or row.name == session]
        if len(members) == 1:
            member = members[0]
            with staff.row_operation(str(member.id)):
                if base_kind(member.kind) == "producer" and isinstance(member.exited, staff.Exited):
                    _ = staff.resume(str(member.id))
                if (isinstance(_move_resume.get(), ResumeOutsideMove) and not isinstance(member.paused, staff.Paused)
                        and not isinstance(member.resume_pending, staff.ResumePending)):
                    shutdown_record.remove_started([str(member.id)])
    return result


def _resume_from_names(session: str, names: LaunchNames, *, why: str, to: str | None, requester: str,
                       keep_workers: bool, client: herdr.Herdr | herdr.LaunchClientSource) -> ResumeResult:
    with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
        record = names.tab_record
        retired = next((row for row in record.retired_producers if session in (row.name, row.id, row.current_session)), None)
        if retired is not None:
            return ResumeFailed(session, f"{retired.name}: old retirement record. Use agents retire {retired.id} to remove the record.")
        member = record.by_member_reference(session)
        matches = [row for row in record.rows if row.name == session or row == member]
        candidates = ", ".join(f"{row.name} ({row.id})" for row in matches[:5])
        if len(matches) > 1:
            return ResumeFailed(session, f"ambiguous name; candidates: {candidates}")
    if matches:
        member = matches[0]
        if member.is_document_worker:
            return ResumeFailed(session, "a fresh document job cannot resume as a continuing worker\n" +
                                staff.DOCUMENT_JOB_CONTINUE_HELP)
        if isinstance(member.worktree, staff.RemovedWorktree):
            return ResumeFailed(session, f"{member.name} is retired. Use agents retire {member.id} to remove the record.")
        with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
            machine = member_machine(member)
            if machine and machine != remote.local_machine():
                route = remote.machine_alias(machine)
                if not isinstance(route, remote.MachineAlias) or route.alias != remote.this_machine():
                    return ResumeFailed(session, f"session is on {machine}")
        try:
            with moves.time_step(moves.MoveStep.PANE_READ):
                current = staff_session_identity.rebind_copy(member)
        except (OSError, ValueError, herdr_types.HerdrFailure, staff.StaffRefused, staff.StaffNotFound) as error:
            return ResumeFailed(session, str(error))
        if current.current_session != member.current_session:
            names = LaunchNames(replace(record, rows=tuple(current if row.id == current.id else row for row in record.rows)))
            member = current
        if base_kind(member.kind) == "producer":
            try:
                saved = producer_creation.read_record(producer_creation.record_path(member.name))
                if (_producer_admission_path(member.name).exists()
                        or isinstance(_pending_producer_opening(member.name, saved), PendingProducerOpening)):
                    return _locked_first_producer_resume(_producer_start_request(member), to=to or "", client=client)
            except (OSError, ValueError) as error:
                return ResumeFailed(session, str(error))
        session = member.current_session
    else:
        if session and Path(session).name == session and session not in {".", ".."}:
            try:
                with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
                    saved = producer_creation.read_record(producer_creation.record_path(session))
                    opening = _pending_producer_opening(session, saved)
                if isinstance(opening, PendingProducerOpening) or _producer_admission_path(session).exists():
                    folder = opening.folder if isinstance(opening, PendingProducerOpening) else producer_folder(session)
                    return _locked_first_producer_resume(ProducerFirstStart(session, folder), to=to or "", client=client)
            except (OSError, ValueError) as error:
                return ResumeFailed(session, str(error))
        with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
            try:
                configuration = (models_registry.launch_configuration(os.environ).text
                    if models_registry.OPERATION_ENVIRONMENT[0] in os.environ else models_registry.registry_text())
                registry = models_registry.parse_registry(configuration)
            except (OSError, ValueError):
                registry = {}
        if session in registry.get(producer_creation.SECTION, {}):
            try:
                return _locked_first_producer_resume(
                    ProducerFirstStart(session, producer_folder(session)), to=to or "", client=client)
            except (OSError, ValueError) as error:
                return ResumeFailed(session, str(error))
        with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
            identities = _codex_name_ids(session)
        if len(identities) > 1:
            return ResumeFailed(session, "ambiguous name; candidates: " + ", ".join(identities))
        if identities:
            session = identities[0]
    result = _resume_once(session, why=why, to=to, requester=requester, names=names, keep_workers=keep_workers, client=client)
    if isinstance(result, SessionNotFound) and not matches:
        nearby = _nearby_resume_names(session, names)
        suffix = "; candidates: " + ", ".join(nearby) if nearby else ""
        return ResumeFailed(session, "unknown name" + suffix)
    return result


def _unit_resume_owner(production: str, unit: StaffRow, record: StaffSnapshot) -> unit_lookup.UnitOwner:
    """Read the unit again while only non-agent holders block its pane."""
    from scripts.production import unit_lookup

    def observe() -> unit_lookup.UnitOwner:
        registry = sessions.read_registry(for_session=unit.current_session, deadline=worker_lifecycle.effective_deadline())
        return unit_lookup.checked_unit(production, unit.name, record=record, registry=registry)

    owner = observe()
    if not isinstance(owner, unit_lookup.NonAgentPaneHolders):
        return owner
    seconds = conf.read("shutdown").number("holder_exit_seconds")
    deadline = monotonic() + operation_deadline.remaining(seconds)
    wait = Event()
    while isinstance(owner, unit_lookup.NonAgentPaneHolders):
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        _ = wait.wait(min(herdr.PANE_POLL_SECONDS, remaining))
        if monotonic() >= deadline:
            break
        try:
            with operation_deadline.within(deadline):
                observed = observe()
        except TimeoutError:
            break
        if monotonic() >= deadline:
            break
        owner = observed
    return owner


def _enrolled_showrunner_worker(row: staff.StaffRow, record: staff.StaffSnapshot) -> bool:
    if base_kind(row.kind) != "worker":
        return False
    owner = record.parent_of(row)
    if owner is None or base_kind(owner.kind) != "showrunner":
        return False
    from scripts.herdr.worker_panes import enrolled_worker_owner

    return isinstance(enrolled_worker_owner(owner), EnrolledPaths)


class ResumeInPane(Enum):
    CURRENT = "use the existing pane resume"


class NoProfileSubmission(Enum):
    NONE = "no saved Move"


class SourceProgram(Enum):
    RETURN = "the model row names the program of the source again"


@dataclass(frozen=True)
class OpenProfileMove:
    """A program change that a resume starts or continues."""

    request: moves.MemberMoveRequest
    original: models_registry.LaunchSettings
    settings: models_registry.LaunchSettings | SourceProgram
    publish_profile: Callable[[], None]
    restore_profile: Callable[[], None]
    pin_account: bool = False
    submission: moves.ProfileSubmission | NoProfileSubmission = NoProfileSubmission.NONE


class NoOpenProfileMove(Enum):
    CURRENT = "the member keeps its program"


def _open_switch_request(row: StaffRow) -> moves.MemberMoveRequest | NoOpenProfileMove:
    claim = moves.read_member_move_claims(row.id).admitted
    if isinstance(claim, moves.MemberMoveClaim) and claim.request.driver is moves.ProfileFamilyMove.SWITCH:
        return claim.request
    return NoOpenProfileMove.CURRENT


def has_open_live_switch(row: StaffRow) -> bool:
    """Check for a program change of a live member that only its resume can finish."""
    return row.kind in staff.LIVE_SWITCH_KINDS and isinstance(_open_switch_request(row), moves.MemberMoveRequest)


def replace_model_row(key: str, expected: str, line: str) -> None:
    """Replace the expected model row, or keep the row that is already correct."""
    configuration = models_registry.current_launch_snapshot()

    def edit(latest: str) -> str:
        saved = registry_rows.rows(latest).get(("roles", key))
        current = saved.line if saved is not None else ""
        if current == line:
            return latest
        if current != expected:
            raise ValueError(f"{key}: the profile changed after the switch published it")
        return registry_rows.replay(latest, [registry_rows.RowChange("roles", key, line)], False)

    saved = models_registry.save_registry(configuration.path, configuration.text, edit(configuration.text),
                                          f"set role profile {key}", edit_latest=edit, publish_conditionally=True)
    if saved.publication == models_registry.RegistryPublication.UNCONFIRMED:
        raise ValueError(f"{key}: profile publication unconfirmed: {saved.detail}")


def _move_member(saved: moves.ProfileSubmission, member: StaffId) -> moves.ProfileMemberResult | NoOpenProfileMove:
    report = cast(moves.ModelPreview, json.loads(saved.result or saved.preview))
    return next((item for item in report.get("members", []) if item["owner"] == member), NoOpenProfileMove.CURRENT)


def _open_profile_move(row: StaffRow, entry: pane_record.PaneLaunch | None) -> OpenProfileMove | NoOpenProfileMove:
    """Find the saved Move of this member that still has to change its program."""
    claimed = _open_switch_request(row)
    for saved in reversed(tuple(moves.profile_submissions())):
        member = _move_member(saved, row.id)
        if isinstance(member, NoOpenProfileMove) or member["actual_profile"]["family"] == member["profile"]["family"]:
            continue
        operation = member["operation_id"] or saved.operation_id
        if isinstance(claimed, moves.MemberMoveRequest) and claimed.operation != operation:
            continue
        configured = member_launch.configured_launch(row.id)
        settings = settings_from_profile(member["profile"], configured.service_tier)
        if isinstance(claimed, NoOpenProfileMove):
            from scripts.agents import worker_switch

            if (worker_switch.saves_setting_only(row, staff.authority_snapshot()) or member["status"] != "scheduled" or profile_switch_is_terminal(row, operation)
                    or configured.account.tool != settings.kind or _producer_current_kind(row, entry) == settings.kind):
                return NoOpenProfileMove.CURRENT
            request = moves.MemberMoveRequest(operation, member["revision"], configured.account.label,
                                              moves.ProfileFamilyMove.SWITCH)
        else:
            request = claimed
        progress = pane_reader.json_object(cast(object, json.loads(saved.progress or "{}")), "profile move progress")
        rows = pane_reader.json_object(progress.get("rollback_rows", progress), "profile move rows")
        change = pane_reader.json_object(rows.get(row.id), f"{row.name}: saved model row")
        key, previous, published = (pane_reader.json_text(change.get(name), f"model row {name}")
                                    for name in ("key", "previous", "published"))
        return OpenProfileMove(request, settings_from_profile(member["actual_profile"]), settings,
                               partial(replace_model_row, key, previous, published),
                               partial(replace_model_row, key, published, previous),
                               pin_account=bool(saved.request_target()[1].account), submission=saved)
    return NoOpenProfileMove.CURRENT


def _read_worker_change(row: StaffRow, hold: worker_panes.WorkerLockHold) -> OpenProfileMove | NoOpenProfileMove:
    """Read the program change of a worker from its saved request, or from its open switch when no request matches.

    Without a request, only the worker lock proves that no other process runs the switch.
    A test worker with no matching request has no change to read: only its group move ends the switch."""
    if not hold.owns(row):
        raise ValueError("the worker lock is not held")
    move = _open_profile_move(row, None)
    request = _open_switch_request(row)
    if isinstance(move, OpenProfileMove) or isinstance(request, NoOpenProfileMove) or row.kind != "worker":
        return move
    return _open_worker_switch(row, request, ProfileSwitchJournal.read(_profile_switch_path(request.operation, row.id), row))


def _clear_worker_switch(row: StaffRow, claim: moves.MemberMoveClaim | moves.NoAdmittedMemberMove) -> None:
    """End a switch that did not change the worker. The caller read the claim before it read the switch."""
    if not isinstance(claim, moves.MemberMoveClaim) or moves.read_member_move_claims(row.id).admitted != claim:
        raise ValueError("the claim of the switch changed")
    _ = staff.end_live_switch(row)
    if not moves.finish_member_move(row.id, claim):
        raise ValueError("the claim of the switch changed")


def _close_worker_change(row: StaffRow, move: OpenProfileMove, hold: worker_panes.WorkerLockHold) -> None:
    """Close the claim and the saved request of a finished switch. This starts no session."""
    from scripts.agents import worker_switch

    with worker_switch.use_task_lock(hold):
        result = _resume_profile_switch(row, staff.authority_snapshot(), move, to="", began=monotonic())
    if isinstance(_open_switch_request(row), moves.MemberMoveRequest):
        raise ValueError(result.reason if isinstance(result, ResumeFailed) else "the claim of the switch is still open")


def _worker_change_start(move: OpenProfileMove, journal: ProfileSwitchJournal) -> ProgramChangeStart:
    """Choose the program and the account that the change starts. A change on its way back starts the old session."""
    if (not isinstance(move.settings, SourceProgram)
            and journal.step not in (ProfileSwitchStep.ROLLBACK_RESERVED, ProfileSwitchStep.ROLLED_BACK)):
        return ProgramChangeStart(move.settings.kind, move.request.account)
    home = journal.source.home
    if not isinstance(home, staff.SessionHome):
        raise ValueError("the journal of the switch does not name the old account")
    return ProgramChangeStart(move.original.kind, _account_label(move.original.kind, home.path))


def prepare_worker_change(row: StaffRow, hold: worker_panes.WorkerLockHold, *, close_finished: bool,
                          by_name: bool = False) -> ProgramChangeStart | ResumeFailed | NoOpenProfileMove:
    """Clear or close a switch that has no session to start, or read what a resume of the change starts.

    A switch that did not change the worker is cleared when the model row names the old program.
    With `close_finished`, a finished switch is closed, and the normal restore starts the session. Without it, the switch stays open.
    Without a saved request, only a resume `by_name` can stop the old session of an active worker.
    Another restore ignores the switch while that session is not proved stopped."""
    session = str(row.current_session)
    try:
        claim = moves.read_member_move_claims(row.id).admitted
        move = _read_worker_change(row, hold)
        if isinstance(move, NoOpenProfileMove):
            return move
        journal = ProfileSwitchJournal.read(_profile_switch_path(move.request.operation, row.id), row)
        if (isinstance(move.settings, SourceProgram) and journal.step is ProfileSwitchStep.ADMITTED
                and not _source_is_fenced(row)):
            _clear_worker_switch(row, claim)
            return NoOpenProfileMove.CURRENT
        if isinstance(move.submission, moves.ProfileSubmission) and moves.profile_submission_is_running(move.submission):
            # A group move keeps the claim of a finished worker until the group ends.
            return NoOpenProfileMove.CURRENT if journal.terminal else ResumeFailed(
                session, "the profile move request is in progress. "
                + f"Run `agents resume {staff.command_reference(row)}` after it ends")
        if (not by_name and not staff.is_paused_or_exited(row) and not isinstance(move.submission, moves.ProfileSubmission)
                and journal.step in (ProfileSwitchStep.ADMITTED, ProfileSwitchStep.FENCED)
                and not isinstance(herdr.read_conversation(row.current_session, move.original.kind), herdr.StoppedConversation)):
            return NoOpenProfileMove.CURRENT
        # A worker that started a new conversation left the switch before the journal got its last step.
        if close_finished and (journal.terminal or _left_live_switch(row) and journal.step is not ProfileSwitchStep.ADMITTED):
            _close_worker_change(row, move, hold)
            return NoOpenProfileMove.CURRENT
        return _worker_change_start(move, journal)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        return ResumeFailed(session, " ".join(str(error).splitlines()))


def resume_worker_program(row: StaffRow, record: StaffSnapshot,
                          hold: worker_panes.WorkerLockHold) -> ResumeResult | NoOpenProfileMove:
    """Start or finish the program change of a worker."""
    from scripts.agents import worker_switch

    move = _read_worker_change(row, hold)
    if isinstance(move, NoOpenProfileMove):
        return move
    with worker_switch.use_task_lock(hold):
        return _resume_profile_switch(row, record, move, to="", began=monotonic())


class WorkerSwitchCleared(Enum):
    CURRENT = "the switch did not change the worker"
    FINISHED = "the switch is finished"


def _use_move_account(row: StaffRow, move: OpenProfileMove, claim: moves.MemberMoveClaim, target: str) -> OpenProfileMove:
    """Start the new session of a switch on the target of the account move, if both use the same program."""
    label = note_file.parse_account_label(target)
    if (isinstance(move.settings, SourceProgram) or target == claim.request.account
            or not isinstance(label, note_file.NumberedAccountLabel) or label.tool != move.settings.kind):
        return move
    group = role_map.member_account_role(moves.member_group(row), move.settings.kind)
    test_member = is_test_kind(row.kind)
    revision = moves.member_move_revision(group, member=row.id, target=target, test_member=test_member)
    if not revision or not moves.pin_member(row.id, group, target, expected_revision=revision, test_member=test_member):
        raise ValueError(f"the account selection does not permit {target}")
    request = replace(claim.request, account=target)
    moves.replace_admitted_member_move_request(row.id, claim, request)
    return replace(move, request=request)


def _source_is_fenced(row: StaffRow) -> bool:
    return isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.fenced


def _open_worker_switch(row: StaffRow, request: moves.MemberMoveRequest, journal: ProfileSwitchJournal) -> OpenProfileMove:
    """Read the open switch of a worker that has no saved request. The model row names the program that it goes to."""
    if row.kind != "worker":
        raise ValueError("the request of the switch is not saved")
    path = _profile_switch_path(request.operation, row.id)
    if not path.is_file() and path.with_suffix(".work.json").is_file():
        raise ValueError("the journal of the switch is missing")
    original = journal.source_settings
    configured = member_launch.configured_launch(row.id)
    if isinstance(original, NoSourceSettings):
        if _source_is_fenced(row) or journal.step is not ProfileSwitchStep.ADMITTED:
            raise ValueError("the journal of the switch does not name the old program")
        # The switch writes its journal before it changes the worker, so this switch is only cleared.
        original = models_registry.LaunchSettings(configured.account.tool, "", "", "")
    if journal.step in (ProfileSwitchStep.ROLLBACK_RESERVED, ProfileSwitchStep.ROLLED_BACK):
        # The switch failed before this move. It ends as failed, as a switch with a saved request does.
        if isinstance(herdr.read_conversation(journal.source.current_session, original.kind), herdr.StoppedConversation):
            # The old session starts with the present settings of its program. A session that runs keeps its own settings.
            original = _move_to_model_row(row, original, request, configured).original
        failed = models_registry.LaunchSettings("claude" if original.kind == "codex" else "codex", "", "", "")
        move = OpenProfileMove(request, original, failed, lambda: None, partial(_restore_model_row, row, original))
    else:
        move = _move_to_model_row(row, original, request, configured)
    _check_switch_work(row, journal, path.with_suffix(".work.json"), move)
    return move


def _check_switch_work(row: StaffRow, journal: ProfileSwitchJournal, path: Path, move: OpenProfileMove) -> None:
    """Refuse a switch that needs its work file when the file is missing or damaged."""
    starts = journal.step is ProfileSwitchStep.ADMITTED
    if journal.terminal or _left_live_switch(row) or starts and not _source_is_fenced(row):
        return
    returns = isinstance(move.settings, SourceProgram)
    if (returns and (starts or journal.step is ProfileSwitchStep.FENCED)
            and isinstance(herdr.read_conversation(row.current_session, move.original.kind), herdr.LiveConversation)):
        return  # The source did not stop, so it only gets its ownership back.
    try:
        work = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        if starts and not returns:
            return  # The switch writes the file again.
        raise ValueError("the work file of the switch is missing") from None
    except ValueError:
        work = None
    if not isinstance(work, dict) or "run" not in work:
        raise ValueError("the work file of the switch is damaged")


def settle_worker_switch(row: StaffRow, record: StaffSnapshot, hold: worker_panes.WorkerLockHold, target: str
                         ) -> ClaudeUp | ResumeFailed | WorkerSwitchCleared | ProgramChangeStart:
    """End the open program change of a worker before its account move. A rollback returns `ResumeFailed`.

    The change of a paused or exited worker stays open and starts nothing, unless it finished or did not change the worker.
    `ProgramChangeStart` then names what the next resume of the worker starts.

    The caller holds the worker lock. A change that cannot end raises the refusal."""
    from scripts.agents import worker_switch

    claim = moves.read_member_move_claims(row.id).admitted
    if not isinstance(claim, moves.MemberMoveClaim):
        raise ValueError(f"{row.name}: the open switch changed")
    held = staff.is_paused_or_exited(row)
    try:
        journal = ProfileSwitchJournal.read(_profile_switch_path(claim.request.operation, row.id), row)
        move = _open_profile_move(row, None)
        if isinstance(move, NoOpenProfileMove):
            move = _open_worker_switch(row, claim.request, journal)
        saved = move.submission
        label = note_file.parse_account_label(target)
        keeps_program = (isinstance(move.settings, SourceProgram)
                         or isinstance(label, note_file.NumberedAccountLabel) and label.tool == move.original.kind)
        # The submission claim refuses while the process of the switch still runs. Without a request, the worker lock does.
        with (moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview)
              if isinstance(saved, moves.ProfileSubmission) and not saved.result else nullcontext()):
            # A resume needs one program in the model row and in the change, so a held worker keeps a change that is only requested.
            if (journal.step is ProfileSwitchStep.ADMITTED and not _source_is_fenced(row) and keeps_program
                    and (not held or isinstance(move.settings, SourceProgram))):
                _clear_worker_switch(row, claim)
                return WorkerSwitchCleared.CURRENT
            if journal.step in (ProfileSwitchStep.ADMITTED, ProfileSwitchStep.FENCED, ProfileSwitchStep.STOPPED,
                                ProfileSwitchStep.EXPORTED):
                move = _use_move_account(row, move, claim, target)
        if held:
            if journal.terminal or _left_live_switch(row) and journal.step is not ProfileSwitchStep.ADMITTED:
                _close_worker_change(row, move, hold)
                return WorkerSwitchCleared.FINISHED
            return _worker_change_start(move, journal)
        # The resume takes the submission claim itself. The worker lock covers the time between the two.
        with worker_switch.use_task_lock(hold):
            result = _resume_profile_switch(row, record, move, to="", began=monotonic())
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        reason = " ".join(str(error).splitlines())
        if held:
            # The move names the command that finishes the change.
            raise ValueError(reason) from error
    else:
        if isinstance(result, ClaudeUp):
            return result
        if (isinstance(result, ResumeFailed)
                and isinstance(moves.read_member_move_claims(row.id).admitted, moves.NoAdmittedMemberMove)):
            return result
        reason = result.reason if isinstance(result, ResumeFailed) else "the worker session was not found"
    request = _open_switch_request(row)
    raise ValueError(open_move_refusal(row, claim.request if isinstance(request, NoOpenProfileMove) else request, failure=reason))


def _open_producer_switch(row: StaffRow) -> moves.MemberMoveRequest | NoOpenProfileMove:
    """Read the switch that an earlier resume of this producer started."""
    claimed = _open_switch_request(row)
    if isinstance(claimed, moves.MemberMoveRequest) and any(
            saved.operation_id == claimed.operation for saved in moves.profile_submissions()):
        return NoOpenProfileMove.CURRENT
    return claimed


def _settle_producer_switch(row: StaffRow, entry: pane_record.PaneLaunch | None, family: staff.NativeFamily
                            ) -> StaffRow | ProfileSwitchPending:
    """End a finished switch, or drop one that did not fence a source of the wanted program."""
    request = _open_producer_switch(row)
    if isinstance(request, NoOpenProfileMove):
        return row
    path = _profile_switch_path(request.operation, row.id)
    journal = ProfileSwitchJournal.read(path, row)
    ended = _end_finished_switch(row, journal, path, request, retain_claim=False)
    if isinstance(ended, ProfileSwitchPending):
        return ended
    if not isinstance(ended, SwitchStepsOpen):
        return ended.member
    claim = moves.read_member_move_claims(row.id).admitted
    if (journal.step is ProfileSwitchStep.ADMITTED and not _source_is_fenced(row) and _producer_current_kind(row, entry) == family
            and isinstance(claim, moves.MemberMoveClaim)):
        row = staff.end_live_switch(row)
        _ = moves.finish_member_move(row.id, claim)
    return row


def _producer_program_change(row: StaffRow, entry: pane_record.PaneLaunch | None, family: staff.NativeFamily
                             ) -> OpenProfileMove | NoOpenProfileMove:
    """Compare the model row of a producer with its session, or continue the switch of an earlier resume."""
    claimed = _open_producer_switch(row)
    journal = (ProfileSwitchJournal.read(_profile_switch_path(claimed.operation, row.id), row)
               if isinstance(claimed, moves.MemberMoveRequest) else NoOpenProfileMove.CURRENT)
    if isinstance(journal, ProfileSwitchJournal) and not isinstance(journal.source_settings, NoSourceSettings):
        original = journal.source_settings
    else:
        current = _producer_current_kind(row, entry)
        if isinstance(current, ProducerFamilyUnavailable) or current == family:
            return NoOpenProfileMove.CURRENT
        saved_settings = member_launch.saved_launch_settings(row, current)
        original = (models_registry.LaunchSettings(current, "", "", "")
                    if isinstance(saved_settings, member_launch.NoSavedSettings) else saved_settings)
    configured = member_launch.configured_launch(row.id)
    if isinstance(claimed, NoOpenProfileMove):
        if original.kind == configured.account.tool:
            return NoOpenProfileMove.CURRENT
        claimed = moves.MemberMoveRequest(uuid4().hex, models_registry.current_launch_snapshot().revision,
                                          configured.account.label, moves.ProfileFamilyMove.SWITCH)
    return _move_to_model_row(row, original, claimed, configured)


def _move_to_model_row(row: StaffRow, original: models_registry.LaunchSettings, request: moves.MemberMoveRequest,
                       configured: member_launch.ConfiguredLaunch) -> OpenProfileMove:
    """Give a member the program of its model row, or its old session when the row names that program again."""
    settings: models_registry.LaunchSettings | SourceProgram = models_registry.LaunchSettings(
        configured.account.tool, configured.model, configured.effort, configured.service_tier)
    if original.kind == settings.kind:
        original, settings = settings, SourceProgram.RETURN
    return OpenProfileMove(request, original, settings, lambda: None, partial(_restore_model_row, row, original))


def _restore_model_row(row: StaffRow, original: models_registry.LaunchSettings) -> None:
    """Give a producer or a worker the model row of the session that runs again."""
    if not original.model:
        raise ValueError(f"{row.name}: the saved launch of the old session names no model")
    configuration = models_registry.current_launch_snapshot()
    record = staff.authority_snapshot()
    if member_launch.staff_launch_settings(row, record, configuration).kind == original.kind:
        return
    role = base_kind(row.kind)
    owner = models_registry.resolve_profile_owner(role, row.id, record)
    edit = models_registry.prepare_profile_edit(role, owner, "", configuration, models_registry.role_profile(
        original.kind, original.model, original.effort))
    saved = models_registry.apply_profile_edit(edit, owner)
    if saved.publication == models_registry.RegistryPublication.UNCONFIRMED:
        raise ValueError(f"{edit.key}: profile publication unconfirmed: {saved.detail}")


def _save_move_result(submission: moves.ProfileSubmission, member: StaffId, result: ProfileSwitchResult) -> None:
    """Close the Move of one member with the result of its switch."""
    report = cast(moves.ModelPreview, json.loads(submission.preview))
    members = report.get("members", [])
    if isinstance(result, ProfileSwitchPending) or [item["owner"] for item in members] != [member]:
        return
    rolled_back = isinstance(result, ProfileSwitchRolledBack)
    status, reason = ("rolled back", result.reason) if rolled_back else ("confirmed", result.note)
    observed = members[0]["actual_profile" if rolled_back else "profile"]
    members[0].update(operation_id=submission.operation_id, status=status, reason=reason, observed_profile=observed)
    report.update(operation_id=submission.operation_id, status=status, reason=reason, observed_profile=observed,
                  exit_code=int(rolled_back))
    moves.finish_profile_submission(submission, json.dumps(report, sort_keys=True))


def _resume_source_program(row: StaffRow, record: StaffSnapshot, move: OpenProfileMove, *, began: float) -> ResumeResult:
    """Give the producer its old session again, and report that session."""
    result = _return_to_source(row, record, move.original, move.request, move.restore_profile)
    if isinstance(result, ProfileSwitchPending):
        return ResumeFailed(str(row.current_session), result.reason)
    journal = ProfileSwitchJournal.read(_profile_switch_path(move.request.operation, row.id), row)
    home = result.member.home
    account = _account_label(move.original.kind, home.path) if isinstance(home, staff.SessionHome) else ""
    source_pane = "" if isinstance(journal.source_pane, NoSourcePane) else journal.source_pane.pane
    return ClaudeUp(str(result.member.current_session), journal.rollback_pane or source_pane, account, monotonic() - began,
                    start_state=ClaudeStartState.STARTED if journal.rollback_pane else ClaudeStartState.ALREADY_RUNNING)


def _resume_profile_switch(row: StaffRow, record: StaffSnapshot, move: OpenProfileMove, *, to: str,
                           began: float) -> ResumeResult:
    """Change the program of the member once, and report the session that runs."""
    settings = move.settings
    if isinstance(settings, SourceProgram):
        return _resume_source_program(row, record, move, began=began)

    def verify() -> None:
        if member_launch.configured_launch(row.id).account.tool != settings.kind:
            raise ValueError(f"{row.name}: the model row changed before the stop")

    continued = not isinstance(_open_switch_request(row), NoOpenProfileMove)
    account = to if to and not continued else move.request.account
    saved = move.submission
    with (moves.claim_profile_submission(saved.request_id, saved.inputs, saved.preview_id, saved.preview)
          if isinstance(saved, moves.ProfileSubmission) and not saved.result else nullcontext(saved)) as submission:
        result = switch_profile(row, record, settings, account, move.request.operation, move.request.revision,
                                move.original, publish_profile=move.publish_profile, verify_profile=verify,
                                restore_profile=move.restore_profile, pin_account=move.pin_account or bool(to))
        if isinstance(submission, moves.ProfileSubmission) and not submission.result:
            _save_move_result(submission, row.id, result)
    if not isinstance(result, ProfileSwitchConfirmed):
        return ResumeFailed(str(row.current_session), result.reason)
    journal = ProfileSwitchJournal.read(_profile_switch_path(move.request.operation, row.id), row)
    return ClaudeUp(str(result.member.current_session), journal.pane, account, monotonic() - began,
                    start_state=ClaudeStartState.STARTED)


def _takeover_pending(row: StaffRow | None) -> bool:
    return row is not None and isinstance(pending_director_opening(row), code_mode.PendingDirectorOpening)


def _resume_through_restart(row: StaffRow, record: StaffSnapshot, entry: pane_launch.NativePaneLaunch | None,
                            client: herdr.Herdr, kind: Literal["claude", "codex"], *,
                            to: str, why: str, configuration: models_registry.LaunchModelConfiguration | None,
                            keep_workers: bool, paused_director: bool, pending: bool, same_pane_continuation: bool,
                            began: float) -> ResumeResult | ResumeInPane:
    with moves.time_step(moves.MoveStep.RESUME_SETUP):
        identity = row.current_session
        switch: code_mode.CodeModeSwitch | code_mode.ResumeConversation = code_mode.ResumeConversation.CURRENT
        if kind == "claude" and not pending:
            home = pane_launch.config_home(entry, record=record) if entry is not None else row.home
            switch = code_mode.switch_for(row, home)
        replacing = isinstance(switch, code_mode.CodeModeSwitch) or pending
        if entry is not None and not replacing and not _enrolled_showrunner_worker(row, record):
            return ResumeInPane.CURRENT
    from scripts.agents import restart

    move = _move_resume.get()
    start_row = (restart.start_row if configuration is None
                 else partial(restart.start_row, configuration=configuration))
    if paused_director:
        accounts_moved = move.account_notice(to) if isinstance(move, MoveResume) else NO_ACCOUNT_MOVE
        notice = resume_message(why, pause=row.paused, backend=kind, move=accounts_moved)
        start_row = partial(start_row, opening=herdr.OpeningPrompt(notice))
    if isinstance(switch, code_mode.CodeModeSwitch):
        start_row = partial(start_row, source_switch=switch)
    if replacing and isinstance(move, MoveResume):
        takeover_mode = (restart.PendingTakeoverMode.LIVE_REPLACEMENT_ONLY if same_pane_continuation
                         else restart.PendingTakeoverMode.ACCOUNT_MOVE)
        start_row = partial(start_row, success_report=restart.RestartSuccessReport.CALLER, takeover_mode=takeover_mode)
    check_group_resume_owner()
    if keep_workers:
        pane = start_row(row, record, client, target_account=to,
                         worker_scope=restart.WorkerRestartScope.SELECTED_ROWS)
    else:
        pane = start_row(row, record, client, target_account=to)
    if replacing:
        current = staff.by_id(row.id)
        if current is None:
            return ResumeFailed(identity, f"{row.name}: the new session binding is unavailable")
        identity = current.current_session
    result = running_on_account(identity, pane, kind=kind)
    if isinstance(result, ClaudeUp):
        if isinstance(move, MoveResume):
            move.checked_takeover = replacing
        return replace(result, elapsed_seconds=monotonic() - began, start_state=ClaudeStartState.STARTED)
    return ResumeFailed(identity, "session did not start") if isinstance(result, sessions.SessionNotLive) else result


def _resume_source_pane(original: pane_launch.LaunchPublication, source_client: herdr.Herdr,
                        record: StaffSnapshot) -> pane_launch.ResumeSourcePane | pane_launch.ResumeSourceAbsent:
    locations = [dict(pane) for pane in source_client.panes()]
    evidence = pane_launch.NativePaneEvidence(locations, source_client.scan_row_panes(record, locations))
    reference = pane_launch.launch_reference(original.entry, record)
    matches = pane_launch.reference_panes(reference, record, source_client,
        {original.entry["pane_id"]: original.entry}, evidence=evidence)
    if len(matches) == 1:
        return pane_launch.ResumeSourcePane(str(matches[0]["pane_id"]))
    pane = original.entry["pane_id"]
    if not any(item["pane_id"] == pane for item in locations):
        return pane_launch.ResumeSourcePane(pane)
    if any(item["pane_id"] == pane for owner_id, panes in evidence.scan.found.items()
           if not isinstance(reference, pane_launch.StaffLaunchReference) or owner_id != reference.id for item in panes):
        return pane_launch.ResumeSourceAbsent.OTHER_OWNER
    return pane_launch.ResumeSourceAbsent.CURRENT


def _start_codex_resume(client: herdr.Herdr, tab: herdr.TabSession, entry: pane_launch.NativePaneLaunch,
                        prepared: herdr.PreparedAgentEnvironment, message: str,
                        configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff
                        ) -> tuple[herdr.AgentLaunched, float]:
    identity = entry["session_id"]
    start_seconds = conf.read("shutdown").number("start_seconds")
    allowed = operation_deadline.remaining(start_seconds)
    began = monotonic()
    work = f"resume of Codex session {identity}: start not confirmed"
    try:
        arguments = member_launch.codex_command(resume_arguments(entry), trust_folder=entry["cwd"]).arguments
        check_group_resume_owner()
        launched = herdr.launch_prepared_agent(client.session, herdr.ExistingPane(tab.pane_id, ""), prepared, "codex",
            arguments, herdr.NoOpeningPrompt(),
            int(allowed * 1000), agent=entry["name"] or identity, client=client, configured=configured)
    except Exception:
        _record_start_spent(start_seconds, allowed, began, work)
        raise
    if isinstance(launched.outcome, herdr.PromptNotSubmitted):
        _record_start_spent(start_seconds, allowed, began, work)
        raise herdr_types.HerdrFailure(launched.outcome.reason)
    if message:
        check_group_resume_owner()
        client.prompt(tab.pane_id, message, target=identity)
    return launched, began


def _finish_saved_resume(original: pane_launch.LaunchPublication, completed: pane_launch.NativePaneLaunch,
                         source_pane: pane_launch.ResumeSourcePane | pane_launch.ResumeSourceAbsent,
                         client: herdr.Herdr, tab: herdr.TabSession, names: LaunchNames) -> None:
    identity = completed["session_id"]
    try:
        destination = pane_record.record_path(client.session)
        attempt = pane_launch.resume_attempt(destination, tab.pane_id)
        proof = names.resume_proof(original.entry, completed)
        source = client if original.path == destination else herdr.Herdr(original.path.stem)
        if isinstance(source_pane, pane_launch.ResumeSourcePane) and (
                original.path != destination or source_pane.pane != tab.pane_id):
            from scripts.agents import restart

            if restart.pane_holds_other_work(source, source_pane.pane, identity):
                return
        pane_launch.finish_restore(original.path, original.entry, attempt, proof, close=client.close_tab_confirmed,
                                   destination=destination, close_source=source.close_tab_confirmed, source_pane=source_pane)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        print(f"{identity}: launch record anomaly: {error}", file=sys.stderr)


def _publish_resume_home(row: StaffRow | None, target: Path) -> None:
    selected_home = staff.SessionHome(target.absolute())
    if row is None or row.home == selected_home:
        return
    try:
        # The launch hook can publish the new home before the start returns.
        current = staff.by_id(row.id)
        if current is None or current.home != selected_home:
            _ = staff.set_home(row.id, selected_home)
    except (staff.StaffUnreadable, staff.StaffNotFound) as error:
        print(f"anomaly: {row.id}: pane home is unavailable: {error}", file=sys.stderr)


def _resume_opening_message(identity: str, row: StaffRow | None, record: StaffSnapshot, why: str,
                            kind: Literal["claude", "codex"], source_label: str, label: str, *,
                            mode: ResumeWorkers | WorkersHeld, keep_workers: bool, paused_director: bool,
                            pause: staff.Active | staff.Paused, suppress_opening: bool) -> str:
    workers: ResumeWorkers | WorkersHeld = NO_WORKERS
    own = NO_OWN_PASS
    detached = ""
    from scripts.production import worker
    try:
        if row is not None and base_kind(row.kind) == "worker":
            from scripts.agents import detached_runs
            from scripts.herdr import worker_panes

            with moves.time_step(moves.MoveStep.WORKER_RECOVERY):
                run = worker_panes.worker_run(row, record=record)
                own = worker.own_pass(row, record, run=worker_panes.DispatchRun(run))
                detached = detached_runs.resume_context(run / detached_runs.DETACHED_RUNS_DIR, row.name)
        elif isinstance(mode, WorkersHeld):
            workers = mode
        elif row is not None and not keep_workers:
            with moves.time_step(moves.MoveStep.WORKER_RECOVERY):
                move = _move_resume.get()
                reads = move.attempt.worker_reads if isinstance(move, MoveResume) and move.attempt else None
                if reads is not None and base_kind(row.kind) == "unit":
                    reads.stopped.add(row.id)
                    workers = worker.resume_workers(row.id, record, reads=reads)
                else:
                    workers = worker.resume_workers(row.id, record)
    except (OSError, ValueError) as error:
        print(f"{identity}: workers anomaly: {error}", file=sys.stderr)
    with moves.time_step(moves.MoveStep.OPENING_BUILD):
        if paused_director:
            move = _move_resume.get()
            accounts_moved = move.account_notice(label) if isinstance(move, MoveResume) else NO_ACCOUNT_MOVE
            message = resume_message(why, pause=pause, backend=kind, move=accounts_moved)
        elif suppress_opening:
            message = ""
        elif isinstance(own, worker.UnsubmittedAssignment):
            message = launcher_prompt(row.id, own.dispatch_id, own.command) if row is not None else ""
            if detached:
                message += "\n" + detached
        else:
            message = resume_message(why, context=why if isinstance(why, ProducerCastMessage) else "",
                                     move=AccountMove(source_label, label) if source_label != label else NO_ACCOUNT_MOVE,
                                     workers=workers, own_pass=own, unit=row, detached=detached) if (kind != "codex" or row is not None) and (
                                         row is None or base_kind(row.kind) != "worker" or isinstance(own, BusyPass) or detached) else ""
    return message


def _prepared_resume_pane(move: MoveResume | ResumeOutsideMove, client: herdr.Herdr,
                          identity: str) -> PreparedMovePane | None:
    if not isinstance(move, MoveResume) or move.attempt is None:
        return None
    source = move.attempt.target.source
    if not isinstance(source, LiveMoveSource) or source.pane is None:
        return None
    saved = source.pane
    if saved.tab.session_id == identity and saved.publication.path == pane_record.record_path(client.session):
        return saved
    return None


def _resume_once(session: str, *, why: str, to: str | None = None, requester: str = "",
                 names: LaunchNames, keep_workers: bool = False,
                 client: herdr.Herdr | herdr.LaunchClientSource = herdr.LaunchClientSource.NEW) -> ResumeResult:
    from scripts.message import send

    began = monotonic()
    identity = session
    original: pane_launch.LaunchPublication | None = None
    attempt_pane = ""
    source_pane: pane_launch.ResumeSourcePane | pane_launch.ResumeSourceAbsent = pane_launch.ResumeSourceAbsent.CURRENT
    name_scope = _resume_names.set(names)
    start_scope = ExitStack()
    try:
        with moves.time_step(moves.MoveStep.PANE_READ):
            client = herdr.Herdr(herdr.shared_session()) if isinstance(client, herdr.LaunchClientSource) else client
            row = names.tab_record.by_current_session(identity)
            pause = row.paused if row is not None else staff.Active()
            move = _move_resume.get()
            prepared = _prepared_resume_pane(move, client, identity)
            tab = prepared.tab if prepared is not None else _tab_of(session, names=names)
        with moves.time_step(moves.MoveStep.RESUME_SETUP):
            paused_director = row is not None and base_kind(row.kind) in ("unit", "showrunner") and isinstance(pause, staff.Paused)
            paused_move = paused_director and isinstance(move, MoveResume)
            keep_workers = keep_workers or paused_director
            exit_continuation = row.resume_pending if row is not None and isinstance(row.exited, staff.Exited) else staff.NoPendingResume()
            own_pane = isinstance(tab, herdr.TabSession) and os.environ.get("HERDR_PANE_ID") == tab.pane_id
            same_pane_continuation = own_pane and (isinstance(pause, staff.Paused) and (not paused_director or paused_move)
                                                  or isinstance(exit_continuation, staff.ResumePending))
            pending = (not same_pane_continuation or isinstance(move, MoveResume)) and _takeover_pending(row)
        if same_pane_continuation and not pending:
            from scripts.agents.restart import SAME_PANE_CONTINUATION_REFUSAL

            return ResumeFailed(identity, SAME_PANE_CONTINUATION_REFUSAL)
        if isinstance(tab, herdr.TabSession):
            identity = tab.session_id or identity
        if isinstance(_move_resume.get(), ResumeOutsideMove):
            send.release_director_batch_for_lifecycle(identity)
        if prepared is not None:
            original = prepared.publication
        else:
            with moves.time_step(moves.MoveStep.PANE_READ):
                original = pane_record.publication_for_session(identity, record=names.tab_record)
        if (isinstance(tab, SessionNotFound) and row is None and original is not None
                and original.path == pane_record.record_path(client.session)
                and any(pane["pane_id"] == original.entry["pane_id"] for pane in client.panes())):
            return tab
        if original is None and isinstance(tab, herdr.TabSession) and row is None:
            with moves.time_step(moves.MoveStep.PANE_READ):
                saved = pane_record.read_strict(client.session).get(tab.pane_id)
            if saved is not None:
                original = pane_launch.LaunchPublication(pane_record.record_path(client.session), saved)
        entry = original.entry if original is not None else None
        if isinstance(why, ProducerCastMessage) and (entry is None or identity != session):
            return ResumeFailed(session, f"No saved launch for conversation {session}. Keep the original pane.")
        source_client = client
        if original is not None:
            with moves.time_step(moves.MoveStep.PANE_READ):
                source_client = client if original.path == pane_record.record_path(client.session) else herdr.Herdr(original.path.stem)
                source_pane = (pane_launch.ResumeSourcePane(prepared.tab.pane_id) if prepared is not None
                               else _resume_source_pane(original, source_client, names.tab_record))
        if entry is None and row is None:
            recovered = _unrecorded_codex_launch(identity)
            if isinstance(recovered, SessionNotFound):
                if isinstance(tab, herdr.TabSession):
                    running = running_on_account(identity, tab.pane_id)
                    if not isinstance(running, sessions.SessionNotLive):
                        return running
                return recovered
            entry = recovered
        if (row is not None and row.kind in staff.LIVE_SWITCH_KINDS and isinstance(move, ResumeOutsideMove)
                and not isinstance(why, ProducerCastMessage)):
            open_move = _open_profile_move(row, entry)
            if isinstance(open_move, OpenProfileMove):
                return _resume_profile_switch(row, names.tab_record, open_move, to=to or "", began=began)
        configuration = None
        if row is not None and base_kind(row.kind) == "producer":
            with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
                configuration = models_registry.launch_snapshot()
                kind = models_registry.producer_launch_settings(
                    name=row.name, staff_id=row.id, kind=row.kind, configuration=configuration).kind
            settled = _settle_producer_switch(row, entry, kind)
            if isinstance(settled, ProfileSwitchPending):
                return ResumeFailed(identity, settled.reason)
            row = settled
            producer_move = _producer_program_change(row, entry, kind)
            if isinstance(producer_move, OpenProfileMove):
                if isinstance(why, ProducerCastMessage):
                    return ResumeFailed(identity, "The producer family changed. Keep the original conversation.")
                return _resume_profile_switch(row, names.tab_record, producer_move, to=to or "", began=began)
            if entry is not None:
                entry = names.resume(entry)
                entry["kind"] = kind
        elif entry is not None:
            with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
                entry = names.resume(entry)
                kind = pane_launch.saved_kind(entry)
        else:
            with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
                kind = pane_launch.current_kind(row) if row is not None else "claude"
        codex_launch = member_launch.LAUNCH_WITHOUT_STAFF
        if row is not None and kind == "codex" and base_kind(row.kind) in ("unit", "showrunner"):
            with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
                codex_launch = member_launch.configured_launch(row.id, resume_family=kind)
            if paused_move and to:
                target = note_file.parse_account_label(to)
                if isinstance(target, note_file.NumberedAccountLabel) and target.tool == "codex":
                    if is_test_kind(row.kind):
                        _ = moves.test_member_account("workers", requested=to)
                    codex_launch = replace(codex_launch, account=target)
        if entry is None and row is not None and not pending and isinstance(codex_launch, member_launch.ConfiguredLaunch):
            from scripts.agents import restart

            _, folder = shutdown_record.launch_folder(row, names.tab_record)
            recovered_kind, environment, arguments = restart.session_launch(identity, row.name)
            if recovered_kind != kind:
                return ResumeFailed(identity, "the saved conversation has a different backend")
            entry = pane_record.launch("", identity, str(folder), environment, [kind, *arguments], kind=kind)
            entry["name"] = row.name
        pane_id = tab.pane_id if isinstance(tab, herdr.TabSession) else ""
        with moves.time_step(moves.MoveStep.REGISTRY_READ):
            running = running_on_account(identity, pane_id, kind=kind)
        if not isinstance(running, sessions.SessionNotLive) and not pending:
            if row is not None and isinstance(running, ClaudeUp) and isinstance(running.pid, int) and running.account != "unknown account":
                member_account.repair_home(row, kind, running.pid)
            return running
        if (prepared is None and row is not None and base_kind(row.kind) == "unit" and not pending
                and (parent := names.tab_record.parent_of(row)) is not None):
            from scripts.production import unit_lookup

            with moves.time_step(moves.MoveStep.REGISTRY_READ):
                match _unit_resume_owner(parent.name, row, names.tab_record):
                    case unit_lookup.UnknownUnit(reason=reason):
                        return ResumeFailed(identity, reason)
                    case unit_lookup.ProvedLiveUnit():
                        return ResumeFailed(identity, "a unit owner is still live")
                    case unit_lookup.ProvedAbsentUnit():
                        pass
        with moves.time_step(moves.MoveStep.RESUME_SETUP):
            mode = worker_mode() if row is not None and not keep_workers else NO_WORKERS
        if isinstance(mode, WorkersHeld) and row is not None and base_kind(row.kind) == "worker" and kind == "codex":
            return ResumeFailed(identity, "no-worker mode keeps Codex workers stopped")
        if row is None and entry is None:
            return SessionNotFound(session)
        if row is not None:
            if (row.kind != "session" and kind == "claude" and to
                    and isinstance(_move_resume.get(), ResumeOutsideMove)):
                _ = accounts.claude_account_dir(to)
                _ = moves.pin_member(row.id, moves.member_group(row), to, test_member=is_test_kind(row.kind))
            result = _resume_through_restart(row, names.tab_record, entry, client, kind, to=to or "",
                why=why, configuration=configuration, keep_workers=keep_workers, paused_director=paused_director,
                pending=pending, same_pane_continuation=same_pane_continuation, began=began)
            if not isinstance(result, ResumeInPane):
                return result
        assert entry is not None
        with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
            from scripts.worktree import worktrees

            entry = entry.copy()
            entry["session_id"] = identity
            entry["cwd"] = str(worktrees.moved_launch_folder(Path(entry["cwd"])))
            entry["environment"] = names.environment(entry)
        if kind == "claude":
            from scripts.worktree import worktree_links

            with moves.time_step(moves.MoveStep.CONVERSATION_PLACE):
                placed = worktree_links.place_conversation(identity, Path(entry["cwd"]))
            if isinstance(placed, worktree_links.ConversationKept):
                print(f"{identity}: conversation anomaly: file kept in place: {placed.reason}", file=sys.stderr)

        with moves.time_step(moves.MoveStep.LAUNCH_SELECTION):
            source = pane_launch.config_home(entry, record=names.tab_record)
            source_label = ""
            if isinstance(source, staff.SessionHome):
                source_label = agent_accounts.codex_home_role_label(source.path) if kind == "codex" else accounts.claude_config_label(source.path)
            else:
                print(f"anomaly: {identity}: session home is unknown; select the normal account", file=sys.stderr)
            configured = codex_launch
            if isinstance(configured, member_launch.LaunchWithoutStaff) and row is not None and row.kind != "session":
                if is_test_kind(row.kind) and configuration is not None:
                    configured = member_launch.configured_launch(row.id, worker_family=kind, resume_family=kind,
                                                                 configuration=configuration)
                else:
                    configured = member_launch.configured_launch(row.id, worker_family=kind, resume_family=kind)
            selected = (accounts.configured_launch_account(configured) if isinstance(configured, member_launch.ConfiguredLaunch)
                        else member_account.resume_account(kind, row if row is not None else SESSION_WITHOUT_STAFF_ROW, to=to or ""))
            implicit = member_account.implicit_claude_resume(
                row if row is not None else SESSION_WITHOUT_STAFF_ROW, entry, to or "")
            if isinstance(selected, accounts.CodexWorkersAccount):
                target_dir, label = selected.home, selected.label
                account_environment = member_launch.codex_command(codex_home=target_dir).environment
            else:
                target_dir, label = selected.dir, selected.label
                account_environment = ({} if isinstance(implicit, pane_launch.ImplicitClaudeHome)
                                       else account_reader.named_account_environment(target_dir))
            if isinstance(implicit, pane_launch.ImplicitClaudeHome):
                entry["environment"] = implicit.environment(entry["environment"])
            else:
                _ = entry.pop("implicit_claude_home", None)
                entry["environment"] = {**entry["environment"], **account_environment}
            expectation = None
            if row is not None and base_kind(row.kind) == "producer":
                if (is_test_kind(row.kind) and configuration is not None
                        and models_registry.producer_profile_is_bound(row.name, configuration)):
                    profile = models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind, configuration=configuration)
                    expectation = pane_record.producer_launch_request(
                        row, row.current_session, Path(entry["cwd"]), target_dir, profile, configuration)
                else:
                    expectation = pane_launch.ProducerLaunchRequest(row.id, row.current_session, kind, Path(entry["cwd"]), target_dir)
                entry["environment"] = expectation.environment(entry["environment"])
        if row is None:
            entry["config_dir"] = str(target_dir)
            previous_home = pane_launch.config_home(original.entry, record=names.tab_record) if original is not None else staff.HomeUnknown()
            if original is not None and (not isinstance(previous_home, staff.SessionHome) or previous_home.path != target_dir):
                try:
                    with moves.time_step(moves.MoveStep.PANE_WRITE):
                        pane_record.write(client.session, pane_launch.without_staff_labels(entry))
                except (OSError, ValueError) as error:
                    print(f"{identity}: account record anomaly: {error}", file=sys.stderr)
        else:
            _ = entry.pop("config_dir", None)
        if row is not None and base_kind(row.kind) == "producer" and not (
                isinstance(tab, herdr.TabSession) and os.environ.get("HERDR_SESSION") == client.session
                and os.environ.get("HERDR_PANE_ID") == tab.pane_id):
            space = herdr.row_workspace(row, names.tab_record, row.name)
            if isinstance(tab, SessionNotFound) or not client.producer_pane(tab.pane_id, str(row.id), space, record=names.tab_record):
                destination = client.producer_row_tab(str(row.id), row.name, space, record=names.tab_record)
                tab = (herdr.TabSession(destination.pane, row.name, "", identity)
                       if isinstance(destination, herdr.ExistingPane) else SessionNotFound(identity))
        elif row is not None and isinstance(tab, SessionNotFound):
            with moves.time_step(moves.MoveStep.PANE_READ):
                own_pane = client.saved_row_tab(str(row.id), row.name, herdr.row_workspace(row, names.tab_record, row.name),
                                                 record=names.tab_record)
                if isinstance(own_pane, herdr.ExistingPane):
                    tab = herdr.TabSession(own_pane.pane, row.name, "", identity)
        if isinstance(tab, SessionNotFound):
            with moves.time_step(moves.MoveStep.PANE_OPEN):
                space = herdr.row_workspace(row or STAFF_ROOT, names.tab_record, entry["name"])
                with herdr.restore_staff(names.tab_record, labels=names.labels):
                    environment = entry["environment"]
                    pane = client.open_tab(space, entry["name"] or identity, entry["cwd"],
                        code_mode.launch_environment(code_mode.live_mode(None, environment), environment))
                entry = entry.copy()
                entry["pane_id"] = pane
                attempt_pane = pane
                tab = next((item for item in client.tab_sessions() if item.pane_id == pane), None)
                if tab is None:
                    raise herdr_types.HerdrFailure("new recovery pane is unavailable")
                tab = replace(tab, session_id=identity)
        elif entry["name"]:
            try:
                with moves.time_step(moves.MoveStep.RETITLE):
                    with herdr.restore_staff(names.tab_record, labels=names.labels):
                        _ = client.retitle(tab.pane_id, entry["name"])
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                print(f"{identity}: title anomaly: {error}", file=sys.stderr)
        message = _resume_opening_message(identity, row, names.tab_record, why, kind, source_label, label,
            mode=mode, keep_workers=keep_workers, paused_director=paused_director, pause=pause,
            suppress_opening=keep_workers or isinstance(pause, staff.Paused) or isinstance(exit_continuation, staff.ResumePending))
        completed = entry
        if expectation is not None:
            start_scope.enter_context(pane_launch.producer_launch_request(expectation))
            completed = expectation.expected_launch(entry)
        if os.environ.get("HERDR_PANE_ID") == tab.pane_id:
            if row is None:
                with ExitStack() as publication:
                    with moves.time_step(moves.MoveStep.PANE_LOCK_WAIT):
                        publication.enter_context(pane_record.locked(client.session))
                    with moves.time_step(moves.MoveStep.PANE_READ):
                        entries = pane_record.read_strict(client.session)
                    pending = cast(pane_launch.CurrentLaunch, pane_launch.without_staff_labels(entry))
                    pending["session_id"] = pane_launch.reference_id(original.entry) if original is not None else identity
                    entries[tab.pane_id] = pending
                    with moves.time_step(moves.MoveStep.PANE_WRITE):
                        pane_record.save(client.session, entries)
            attempt_pane = tab.pane_id
            launch = configuration if kind == "claude" else None
            check_group_resume_owner()
            _exec_in_own_pane(tab, entry, label, message, configuration=launch)
        started: herdr.AgentLaunched | sessions.LiveSessionProcess
        codex_notice = ""
        if kind == "codex":
            if paused_move:
                codex_notice, message = message, ""
            prepared = herdr.prepare_session_environment(identity, entry["cwd"], entry["environment"], herdr.NO_ENVIRONMENT_REMOVALS)
            if isinstance(prepared, nix_env.Refused):
                raise OSError(str(prepared))
            attempt_pane = tab.pane_id
            started, began = _start_codex_resume(client, tab, entry, prepared, message, configured)
        else:
            with moves.time_step(moves.MoveStep.REGISTRY_READ):
                live = _resume_liveness(identity)
            if isinstance(live, sessions.SessionLivenessUnknown):
                raise herdr_types.HerdrFailure(live.reason)
            if isinstance(live, sessions.SessionNotLive):
                with moves.time_step(moves.MoveStep.RESUME_SETUP):
                    check_group_resume_owner()
                    attempt_pane = tab.pane_id
                live = _start_session(tab, entry, label, message,
                                      **({"configuration": configuration} if configuration is not None else {}))
            started = live
        check_group_resume_owner()
        _publish_resume_home(row, target_dir)
        if original is not None:
            with moves.time_step(moves.MoveStep.PANE_RESTORE):
                _finish_saved_resume(original, completed, source_pane, client, tab, names)
        attempt_pane = ""
        if codex_notice:
            running = ClaudeUp(identity, tab.pane_id, label, monotonic() - began)
            return _submit_pause_move_prompt(client, running, codex_notice)
        if isinstance(_move_resume.get(), ResumeOutsideMove):
            _watch_resume(identity, tab.pane_id, label, started, requester, why)
        if isinstance(started, sessions.LiveSessionProcess):
            if isinstance(move := _move_resume.get(), MoveResume):
                move.process = started
            return ClaudeUp(identity, tab.pane_id, label, monotonic() - began, pid=started.pid)
        return ClaudeUp(identity, tab.pane_id, label, monotonic() - began)
    except (OSError, ValueError, staff.StaffRefused, ProductionPathsError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        if original is not None and attempt_pane:
            try:
                cleanup_client = herdr.Herdr(herdr.shared_session())
                destination_path = pane_record.record_path(cleanup_client.session)
                attempt = pane_launch.resume_attempt(destination_path, attempt_pane)
                pane_launch.finish_restore(original.path, original.entry, attempt, pane_launch.FailedResume(),
                                           close=cleanup_client.close_tab_confirmed, destination=destination_path, source_pane=source_pane)
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as cleanup:
                return ResumeFailed(identity, f"{error}; cleanup failed: {cleanup}")
        return ResumeFailed(identity, str(error))
    finally:
        _resume_names.reset(name_scope)
        start_scope.close()


def _watch_resume(identity: str, pane: str, account: str,
                  started: herdr.AgentLaunched | sessions.LiveSessionProcess, requester: str, why: str, *,
                  move_batch: str = "") -> None:
    try:
        if isinstance(started, herdr.AgentLaunched):
            observed = running_on_account(identity, pane, kind="codex")
            if not isinstance(observed, ClaudeUp) or not isinstance(observed.pid, int):
                raise OSError(observed.reason if isinstance(observed, ResumeFailed) else "process id is unavailable")
            pid = observed.pid
        else:
            pid = started.pid
        generation = (started.started if isinstance(started, sessions.LiveSessionProcess)
                      and isinstance(started.started, str) else sessions.process_start(pid))
        if generation:
            kind = "codex" if isinstance(started, herdr.AgentLaunched) else "claude"
            stay = _failure_stay_deadline(identity, pid, generation, kind, observed_at=monotonic())
            _ = _detach(["stay", "--session", identity, "--pane", pane,
                     "--account", account, "--pid", str(pid), "--generation", generation, "--why", why,
                     *_failure_stay_arguments(stay),
                     *(["--move-batch", move_batch] if move_batch else []),
                     *(["--requester", requester] if requester else [])], "stay")
        else:
            print(f"{identity}: observer anomaly: process generation is unavailable", file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{identity}: observer anomaly: {error}", file=sys.stderr)


_STOP_RESUME_PROGRAM = Path(__file__).resolve()
_DETACHED_START_SECONDS = 15
_WARN_SEND_SECONDS = 15
_MOVE_INITIATOR_ENV = "ACCOUNTS_MOVE_INITIATOR"
_RETRY_BATCH_ENV = "ACCOUNTS_RETRY_BATCH"
_console_retry: ContextVar[str] = ContextVar("console_retry", default="")


class DetachedStartupUnconfirmed(OSError):
    """The launcher could not confirm whether it released the child."""


def _record_detached_start_stop(task: str) -> None:
    limit_stops.record(limit_stops.CodeLimit("scripts/agents/stop_resume.py _DETACHED_START_SECONDS"),
                       _DETACHED_START_SECONDS, f"detached {task} start not confirmed")


def _record_start_spent(start_seconds: float, allowed: float, began: float, work: str) -> None:
    """Record a herdr start or prompt that failed after it used the time shutdown start_seconds gave it."""
    limit_stops.record_spent(limit_stops.ConfigLimit("shutdown", "start_seconds"), start_seconds, allowed,
                             monotonic() - began, work)


def _with_options(command: list[str], *options: str) -> list[str]:
    """Put options before the `--` that starts the session list, so the parser does not read them as sessions."""
    boundary = command.index("--") if "--" in command else len(command)
    return [*command[:boundary], *options, *command[boundary:]]


def _launch_mac_with_log(command: list[str], environment: dict[str, str], log_fd: int) -> None:
    if command[2] == "batch":
        parent, child = socket.socketpair()
        with parent, child:
            ready_fd = child.fileno()
            _ = subprocess.Popen(_with_options(command, "--ready-fd", str(ready_fd)), env=environment,
                                 start_new_session=True, stdin=subprocess.DEVNULL, stdout=log_fd, pass_fds=(ready_fd,))
            child.close()
            parent.settimeout(_DETACHED_START_SECONDS)
            try:
                ready = parent.recv(1)
            except TimeoutError:
                _record_detached_start_stop(command[2])
                raise
            if ready != b"1":
                raise OSError("The detached move exited before it confirmed readiness")
            try:
                parent.sendall(b"1")
            except OSError as error:
                raise DetachedStartupUnconfirmed(str(error)) from error
        return
    read_fd, ready_fd = os.pipe()
    try:
        try:
            _ = subprocess.Popen(_with_options(command, "--ready-fd", str(ready_fd)), env=environment,
                                 start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=log_fd, pass_fds=(ready_fd,))
        finally:
            os.close(ready_fd)
        if not select.select([read_fd], [], [], _DETACHED_START_SECONDS)[0]:
            _record_detached_start_stop(command[2])
            raise subprocess.TimeoutExpired(command, _DETACHED_START_SECONDS)
        if not os.read(read_fd, 1):
            raise OSError("The detached process exited before it confirmed the log claim")
    finally:
        os.close(read_fd)


def notify_ready(ready_fd: int | None, *, systemd: bool, acknowledge: bool = False) -> None:
    """Confirm the start of a detached process to the parent that waits in `_detach`."""
    if ready_fd is not None:
        if acknowledge:
            with socket.socket(fileno=ready_fd) as channel:
                channel.sendall(b"1")
                if channel.recv(1) != b"1":
                    raise OSError("The parent did not confirm readiness")
        else:
            try:
                _ = os.write(ready_fd, b"1")
            finally:
                os.close(ready_fd)
    if systemd:
        address = os.environ.pop("NOTIFY_SOCKET", "")
        if not address:
            raise OSError("The systemd readiness socket is unavailable because NOTIFY_SOCKET is missing")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
            notifier.connect("\0" + address[1:] if address.startswith("@") else address)
            _ = notifier.send(b"READY=1")


# A detached child is no caller session: a check of its own session must not find the caller.
_CALLER_IDS = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")


def _detach(arguments: list[str], task: str, *, program: Path = _STOP_RESUME_PROGRAM, log: Path | None = None,
            log_fd: int | None = None, initiator: moves.MoveInitiator = moves.MoveInitiator.HAND) -> Path:
    """Run lifecycle work outside the caller's stop boundary."""
    from scripts.production import showrunners

    # Capture the registry identity before the child loses the caller's session id.
    if "--requester" not in arguments:
        requester = "" if initiator is moves.MoveInitiator.CONSOLE else showrunners.own_name()
        options = ["--requester", requester]
        arguments = _with_options(arguments, *options)
    if log is None:
        logs = shutdown_state_root() / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        log = logs / f"{task}-{uuid4().hex}.log"
    environment = dict(os.environ)
    for caller in _CALLER_IDS:
        _ = environment.pop(caller, None)
    origin: tuple[str, ...] = ()
    if initiator is moves.MoveInitiator.CONSOLE:
        environment[_MOVE_INITIATOR_ENV] = initiator.value
        origin = (f"{_MOVE_INITIATOR_ENV}={initiator.value}",)
        if parent := _console_retry.get():
            environment[_RETRY_BATCH_ENV] = parent
            origin += (f"{_RETRY_BATCH_ENV}={parent}",)
    log_options = ["--log", str(log)]
    if log_fd is not None:
        log_options.extend(("--log-fd", "1"))
    command = [sys.executable, str(program), arguments[0], *log_options, *arguments[1:]]
    if log_fd is not None:
        if sys.platform == "darwin":
            _launch_mac_with_log(command, environment, log_fd)
        else:
            # Keep the descriptor open until the child claims the log.
            source = f"/proc/{os.getpid()}/fd/{log_fd}"
            batch_launch = arguments[0] == "batch"
            if batch_launch:
                environment["LC_ALL"] = "C"
            try:
                _ = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "--service-type=notify",
                                    "--expand-environment=no", *(f"--setenv={setting}" for setting in origin),
                                    f"--property=StandardOutput=append:{source}",
                                    "--property=StandardError=journal",
                                    *(f"--property=UnsetEnvironment={caller}" for caller in _CALLER_IDS),
                                    *_with_options(command, "--notify-systemd")], env=environment, stdin=subprocess.DEVNULL,
                                   capture_output=True, text=True, errors="replace" if batch_launch else None,
                                   check=True, timeout=_DETACHED_START_SECONDS)
            except (OSError, subprocess.SubprocessError) as error:
                if isinstance(error, subprocess.TimeoutExpired):
                    _record_detached_start_stop(arguments[0])
                if not batch_launch:
                    if isinstance(error, subprocess.TimeoutExpired):
                        raise DetachedStartupUnconfirmed(str(error)) from error
                    raise
                if isinstance(error, OSError) and cast(object, error.filename) == "systemd-run":
                    raise
                if isinstance(error, subprocess.CalledProcessError) and error.returncode > 0:
                    stderr = cast(object, error.stderr)
                    diagnostic = stderr.strip() if isinstance(stderr, str) else ""
                    # These errors occur before systemd accepts the start request.
                    if diagnostic.startswith(("Failed to connect to system bus:", "Failed to connect to user bus:",
                                              "Failed to start transient service unit: Access denied")):
                        raise OSError(moves.move_failure_reason(diagnostic)) from None
                raise DetachedStartupUnconfirmed("The launcher could not confirm the move start.") from None
    elif sys.platform == "darwin":
        _ = subprocess.Popen(command, env=environment, start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        try:
            _ = subprocess.run(["systemd-run", "--user", "--collect", "--quiet", "--no-block",
                                "env", *(option for caller in _CALLER_IDS for option in ("-u", caller)), *origin, *command],
                               env=environment, stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, check=True, timeout=_DETACHED_START_SECONDS)
        except subprocess.TimeoutExpired:
            _record_detached_start_stop(arguments[0])
            raise
    return log


detach = _detach


def _handoff_batch(selected: list[str], target: str, why: str, warn_seconds: int, cause: moves.MoveCause,
                   source_accounts: Mapping[str, str], *, scheduled: moves.MovePreparation | None = None,
                   staff_members: tuple[str, ...] = ()) -> None:
    batch = _move_batch.get()
    identities = {session: batch.native_sessions[session] for session in selected}
    group = ("--group", batch.intent.group) if isinstance(batch.intent, moves.FollowGroupAccount) else ()
    if isinstance(batch.intent, moves.SelectedGroupMove):
        group += ("--selection-id", batch.intent.selection_id)
    group_scope = ("--explicit-group-scope",) if batch.intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT else ()
    user = ("--user-command", "--move-deadline", str(batch.deadline)) if batch.user_command else ()
    restart = ("--restart",) if batch.restart else ()
    startup = (() if scheduled is None else
               ("--scheduled-trigger", str(scheduled.triggered_at), "--scheduled-parent", str(os.getpid())))
    logs = shutdown_state_root() / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / f"move-{uuid4().hex}.log"
    # The child takes batch progress before it confirms readiness.
    with log.open("ab") as stream:
        if scheduled is None:
            _publish_batch_progress(batch)
        try:
            _ = _detach(["batch", "--target", target, *group, *group_scope, *user, *restart, *startup, "--why", why,
                         "--cause", cause,
                         "--warn-seconds", str(warn_seconds), "--request-id", batch.request_id,
                         *(arg for member in staff_members for arg in ("--staff-member", member)),
                         *(arg for session, identity in identities.items() if (label := source_accounts.get(session))
                           for arg in ("--source-account", f"{identity}={label}")),
                         "--", *identities.values()], "move", log=log, log_fd=stream.fileno())
        except DetachedStartupUnconfirmed:
            batch.progress = NoMoveProgress()
            raise
        batch.progress = NoMoveProgress()


def _handoff_locked_moves(selected: Mapping[str, str], locks: Mapping[str, LockedMoveRow], target: str,
                          why: str, warn_seconds: int, cause: moves.MoveCause,
                          sources: Mapping[str, str]) -> dict[str, MoveResult]:
    for session in selected:
        if session in locks:
            locks[session].lock.close()
    try:
        _handoff_batch(list(selected), target, why, warn_seconds, cause, sources)
    except DetachedStartupUnconfirmed as error:
        batch = _move_batch.get()
        # The child can already own these claims.
        batch.claimed.difference_update(selected.values())
        batch.queued.difference_update(selected.values())
        return {session: StopFailed(identity, str(error)) for session, identity in selected.items()}
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return {session: StopFailed(identity, str(error)) for session, identity in selected.items()}
    return {session: MoveHandedOff(identity) for session, identity in selected.items()}


@dataclass(frozen=True)
class FailureStayDeadline:
    failure_id: str
    at: float
    kind: Literal["claude", "codex"]


class FailureStaySource(Enum):
    CAPTURE = "capture"


def _failure_stay_deadline(identity: str, pid: int, generation: str,
                           kind: Literal["claude", "codex"], *, observed_at: float
                           ) -> FailureStayDeadline | shutdown_failures.NoActiveRestartFailure:
    try:
        failure = shutdown_failures.active(identity)
        if isinstance(failure, shutdown_failures.ActiveRestartFailure):
            stay = conf.read("shutdown").number("stay_seconds")
            began = accounts.session_started_at(pid, generation)
            deadline = observed_at + stay
            if isinstance(began, datetime):
                age = (datetime.now(timezone.utc) - began).total_seconds()
                deadline = min(deadline, monotonic() + max(0.0, stay - age))
            return FailureStayDeadline(failure.id, deadline, kind)
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError) as error:
        print(f"{identity}: could not read the restart failure: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return shutdown_failures.NoActiveRestartFailure()


def _failure_stay_arguments(stay: FailureStayDeadline | shutdown_failures.NoActiveRestartFailure) -> list[str]:
    if isinstance(stay, FailureStayDeadline):
        return ["--failure-id", stay.failure_id, "--failure-deadline", str(stay.at), "--failure-kind", stay.kind]
    return ["--failure-id", ""]


def _confirm_failure_stay(identity: str, account: str, pid: int, generation: str,
                          stay: FailureStayDeadline) -> bool:
    try:
        if monotonic() < stay.at or not _same_process(pid, generation):
            return False
        if stay.kind == "codex":
            native = pane_reader.native_process(pid, stay.kind)
            if native.current_identity != identity or native.started != generation:
                return False
        exhausted = accounts.exhausted_account(account, datetime.now(timezone.utc))
        if isinstance(exhausted, accounts.ExhaustedAccount):
            # The quota check stops this session again, so the outage continues until the reset.
            shutdown_failures.end_at(identity, stay.failure_id, exhausted.reset)
            return False
        shutdown_failures.close(identity, stay.failure_id)
        return True
    except Exception as error:
        print(f"{identity}: could not close the restart failure: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return False


def _await_failure_stay(identity: str, account: str, pid: int, generation: str, stay: FailureStayDeadline) -> None:
    time.sleep(max(0.0, stay.at - monotonic()))
    _ = _confirm_failure_stay(identity, account, pid, generation, stay)


def _check_stay(identity: str, pane: str, account: str, pid: int, generation: str,
                requester: str = "", why: str = "", *,
                turn: MoveTurn | None = None, move_batch: str = "",
                failure_stay: FailureStayDeadline | shutdown_failures.NoActiveRestartFailure |
                FailureStaySource = FailureStaySource.CAPTURE) -> str:
    """Observe the started generation after the command returns; recovery belongs to the watchdog."""
    settings = conf.read("shutdown")
    began = monotonic()
    next_check = began
    if turn is None:
        deadline = began + settings.number("stay_seconds")
    else:
        deadline = worker_lifecycle.effective_deadline(turn.submitted_at + settings.number("opening_prompt_seconds"))
    if failure_stay is FailureStaySource.CAPTURE:
        kind = "codex" if account.startswith("codex") else "claude"
        failure_stay = _failure_stay_deadline(identity, pid, generation, kind, observed_at=began)
    if turn is None and isinstance(failure_stay, FailureStayDeadline):
        # An exit in this window is an early exit of the same outage, so the failure stays open until the window ends.
        failure_stay = replace(failure_stay, at=max(failure_stay.at, deadline))
    checked_failure_stay = False
    while _same_process(pid, generation):
        now = monotonic()
        remaining = deadline - now
        if isinstance(failure_stay, FailureStayDeadline) and not checked_failure_stay:
            until_failure_check = failure_stay.at - now
            if until_failure_check <= 0:
                checked_failure_stay = True
                if _confirm_failure_stay(identity, account, pid, generation, failure_stay):
                    failure_stay = shutdown_failures.NoActiveRestartFailure()
                if remaining > 0:
                    continue
            else:
                remaining = min(remaining, until_failure_check)
        if turn is not None:
            if remaining <= 0:
                return _NO_MOVE_ANSWER
            if now >= next_check:
                if turn.answered_or_compacting():
                    return "" if monotonic() < deadline else _NO_MOVE_ANSWER
                next_check = now + 1.0
            remaining = min(remaining, next_check - now)
        elif remaining <= 0:
            return ""
        time.sleep(operation_deadline.remaining(min(0.1, remaining)))
    return _early_exit(identity, pane, account, monotonic() - began, requester=requester, why=why, generation=generation,
                       failure_id=failure_stay.failure_id if isinstance(failure_stay, FailureStayDeadline) else "",
                       move_batch=move_batch)


def _send_move_push(push: RenderedPush, key: str) -> bool:
    from scripts.message import send_budget, send_result
    from scripts.notify import push_texts, review

    try:
        window = conf.read("accounts").whole("move.alert_repeat_minutes")
        limit = review.user_send_seconds()
        command = push_texts.user_send_argv(push, key=key, timeout=limit)
        command.extend(("--repeat-minutes", str(window)))
        done = subprocess.run(command, capture_output=True, text=True, check=False,
                              timeout=send_budget.user_seconds(limit))
    except (OSError, ValueError, subprocess.SubprocessError):
        print("shutdown: could not send the move result", file=sys.stderr)
        return False
    result = send_result.send_outcome(done.returncode, done.stdout)
    if not (isinstance(result, send_result.ConfirmedSendOutcome) and
            result.header.outcome in ("sent", "skipped", "kept", "replaced")):
        print("shutdown: the sender did not confirm the move result", file=sys.stderr)
        return False
    return True


# The Restart failed row on the Alerts page (scripts/alerts/registry.py).
RESTART_FAILED_ALERT = 40


def restart_failure_recorded(identity: str) -> bool:
    try:
        return isinstance(shutdown_failures.active(identity), shutdown_failures.ActiveRestartFailure)
    except (OSError, ValueError) as error:
        print(f"{identity}: could not read the restart failure: {error}", file=sys.stderr)
        return False


def has_restart_failures() -> bool:
    try:
        return shutdown_failures.any_active()
    except (OSError, ValueError) as error:
        print(f"Could not read restart failures: {error}", file=sys.stderr)
        return False


def observe_restart_stay(identity: str, pane: str, kind: Literal["claude", "codex"]) -> None:
    """Confirm the stay for a restart that returns before the process deadline."""
    try:
        live = running_on_account(identity, pane, kind=kind, capture_generation=True)
        if not isinstance(live, LiveMoveSource) or live.session.account in ("", "unknown account"):
            return
        account = live.session.account
        stay = _failure_stay_deadline(identity, live.pid, live.started, kind, observed_at=monotonic())
        if not isinstance(stay, FailureStayDeadline):
            return
        if monotonic() >= stay.at:
            _ = _confirm_failure_stay(identity, account, live.pid, live.started, stay)
            return
        _ = _detach(["stay", "--session", identity, "--pane", pane, "--account", account,
                     "--pid", str(live.pid), "--generation", live.started, "--confirm-only",
                     "--requester", "", *_failure_stay_arguments(stay)], "restart-stay")
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"{identity}: could not schedule the restart stay: {error}", file=sys.stderr)


def _is_test_session(identity: str, name: str) -> bool:
    """Read the test name first. A removed row or a replaced conversation has no staff row for the identity.

    An unreadable record keeps the phone alert of a session without a test name.
    """
    if is_test_role(name):
        return True
    try:
        row = staff.snapshot().by_member_reference(identity)
    except (staff.StaffUnreadable, ValueError) as error:
        print(f"{identity}: staff anomaly: {error}", file=sys.stderr)
        return False
    return row is not None and is_test_kind(row.kind)


def _send_test_notice(text: str, key: str) -> bool:
    """Tell the producer of account faults. A live producer never owns a test session."""
    from scripts.production import duty_alert, unrouted_alert

    try:
        recipient = duty_alert.recipient(staff.Duty.ACCOUNT_FAULTS)
        unrouted_alert.send_message(recipient.address, "accounts", recipient.message(text), key=key)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"accounts: could not send the test session notice: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return False
    return True


def _test_restart_text(name: str, account: str, quota: accounts.ExhaustedAccount | accounts.AccountHasQuota) -> str:
    text = f"The test session {name} did not start on {account}."
    if isinstance(quota, accounts.ExhaustedAccount):
        text += f" {account} has 0% of its usage left until {quota.until}."
    return text


@dataclass(frozen=True)
class RestartAfterMove:
    """The known facts of the move before a failed restart. An empty field is not known.

    The target of the move can differ from the account that the session came up on.
    """

    group: str
    source: str
    target: str


class RestartWithoutMove:
    """No saved move put the session on this account."""


def _move_before_restart(identity: str, notice: RestartFailureNotice) -> RestartAfterMove | RestartWithoutMove:
    """Decide if the restart failed after an account move. Only a record of the mover is proof.

    The stay check that a move starts names its batch. An unfinished move keeps its request, and the request
    must name the account of the failure.
    """
    batch_id, group, source, target = notice.get("move_batch", ""), "", "", ""
    try:
        if not batch_id:
            request = moves.read_latest_request(identity)
            if not isinstance(request, moves.LatestMoveRequest):
                return RestartWithoutMove()
            named = moves.claude_move_group(request.target.removeprefix("group:"))
            if (accounts.current_move_account(named) if named else request.target) != notice["account"]:
                return RestartWithoutMove()
            batch_id, group, source, target = request.request_id, named or "", request.source_account, notice["account"]
    except (OSError, RuntimeError, ValueError) as error:
        print(f"{identity}: could not read the move request: {error}", file=sys.stderr)
        return RestartWithoutMove()
    try:
        progress = moves.read_tracked_move(batch_id).progress
    except (OSError, RuntimeError, ValueError) as error:
        print(f"{identity}: could not read the move record: {error}", file=sys.stderr)
        return RestartAfterMove(group, source, target)
    references = {identity}
    try:
        row = staff.snapshot().by_member_reference(identity)
        if row is not None:
            references.add(row.id)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"{identity}: could not read the staff row for the move fault: {error}", file=sys.stderr)
    member = next((member for member in progress.members if member.member.reference in references), None)
    return RestartAfterMove(group or moves.claude_move_group(progress.group) or "",
                            source or (member.source_account or "" if member is not None else ""),
                            target or (progress.target if isinstance(progress.target, str) else ""))


def _send_restart_move_fault(notice: RestartFailureNotice, move: RestartAfterMove, name: str, key: str) -> bool:
    from scripts.accounts import move_faults

    account = notice["account"]
    exhausted = accounts.exhausted_account(account, datetime.now(timezone.utc))
    quota = f"{account} has 0% of its usage left until {exhausted.until}" if isinstance(exhausted, accounts.ExhaustedAccount) else ""
    command = shlex.join(["agents", "resume", notice["reference"], *(("--to", move.target) if move.target else ())])
    return move_faults.send(move_faults.MoveFault(
        f"{name} did not start after its move.", "; ".join(filter(None, (notice.get("cause", ""), quota))),
        f"Start it again: {command}", group=move.group, accounts_to_leave=(move.source,) if move.source else (),
        next_account=move.target, sessions=(name,)), key)


def send_restart_failure(identity: str, notice: RestartFailureNotice) -> bool:
    """Deliver one alert for the active failure. A switched-off alert counts as sent.

    The alert of a test session goes to a producer. A failure after a move sends alert 82. Others send a phone alert.
    """
    from scripts.alerts import switch
    from scripts.notify.push_texts import render

    account, session = notice["account"], notice["session"]

    def send(key: str) -> bool:
        # These reads run only when a message is due.
        test = _is_test_session(identity, session)
        move = RestartWithoutMove() if test else _move_before_restart(identity, notice)
        if isinstance(move, RestartAfterMove):
            return _send_restart_move_fault(notice, move, session or identity, key)
        if not switch.allowed(RESTART_FAILED_ALERT):
            return True
        exhausted = accounts.exhausted_account(account, datetime.now(timezone.utc))
        if test:
            return _send_test_notice(_test_restart_text(session or identity, account, exhausted), key)
        if isinstance(exhausted, accounts.ExhaustedAccount):
            return _send_move_push(render("accounts.restart_waits_for_quota", account=account, session=session,
                                          identity=identity, reset=exhausted.until), key)
        return _send_move_push(render("accounts.restart_failed", account=account, session=session,
                                      identity=identity, reference=notice["reference"]), key)

    try:
        return shutdown_failures.deliver(identity, notice, send)
    except (OSError, ValueError) as error:
        print(f"{identity}: could not record the restart notice: {' '.join(str(error).splitlines())}", file=sys.stderr)
        return False


def _early_exit(identity: str, pane: str, account: str, elapsed: float, *, requester: str = "",
                why: str = "", failure: str = "", generation: str = "", failure_id: str = "", move_batch: str = "") -> str:
    """Build one actionable outcome for the showrunner, user push and stay log."""
    reporting = _move_failure_reporting.get()
    if isinstance(reporting, DeferredUnitMoveFailure):
        return failure or f"{reporting.name} stopped {elapsed:.1f} s after its move to {account}"
    from scripts.production import showrunners, staff_sources
    from scripts.accounts import unit_watchdog

    try:
        record = staff.snapshot()
    except (staff.StaffUnreadable, ValueError) as error:
        print(f"{identity}: staff anomaly: {error}", file=sys.stderr)
        record = staff.StaffSnapshot(())
    row = record.by_current_session(identity)
    entries = pane_record.read(herdr.shared_session())
    entry = entries.get(pane)
    entry = entry if entry and (pane_launch.reference_id(entry) == identity
        or row is not None and record.by_member_reference(pane_launch.reference_id(entry)) == row) else None
    environment = entry["environment"] if entry else {}
    session_name = row.name if row is not None else str(entry.get("name", "")) if entry else ""
    name = session_name or identity
    unit = row.name if row is not None and base_kind(row.kind) == "unit" else ""
    notice = None
    if isinstance(_move_resume.get(), ResumeOutsideMove) and environment.get(PROBE_ENV) != "1":
        unique = bool(session_name) and len(pane_launch.named_references(session_name, record, entries)) == 1
        reserved = any(session_name == row.name for row in record.retired_producers)
        reference = session_name if unique and not reserved else identity
        notice = shutdown_failures.RestartFailureNotice(account=account, generation=generation,
                                                        session=session_name, reference=reference,
                                                        cause=failure or f"it stopped {elapsed:.1f} s after its start")
        if move_batch:
            notice["move_batch"] = move_batch
        if failure_id:
            notice["failure_id"] = failure_id
        try:
            notice = shutdown_failures.prepare(identity, notice)
        except (OSError, ValueError) as error:
            print(f"{identity}: could not save the restart failure: {error}", file=sys.stderr)
    exited = unit_watchdog.ExitRecovery(identity, notice, origin=(
        unit_watchdog.WatchdogResumeExit(unit, account) if unit and why == unit_watchdog.RECOVERY_REASON
        else unit_watchdog.OtherResumeExit()), kind="test_unit" if row is not None and row.kind == "test_unit" else "unit")
    if unit:
        try:
            recovery = unit_watchdog.run(datetime.now(timezone.utc), dry_run=False, exited=exited)
            next_step = "; ".join(recovery) if recovery else "watchdog reported no recovery action"
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            next_step = f"watchdog could not recover it: {error}"
    else:
        command = "agents resume " + shlex.join([name, "--to", account, "--why", why or "retry after early exit"])
        next_step = f"resume it: {command}"
    cause = (f"{name}: resume on {account} failed: {failure}; {next_step}" if failure else
             f"{name} stopped {elapsed:.1f} s after its move or resume to {account}; {next_step}")
    try:
        name = staff_sources.unit_parent(unit, identity).name if unit else requester
        if name:
            print(showrunners.tell(name, f"resume-ended-{identity}-{uuid4().hex}", cause, sender="shutdown"))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"{identity}: could not tell showrunner: {error}")
    if notice is not None and not exited.managed:
        _ = send_restart_failure(identity, notice)
    return cause


def _warn_session(session: str, target: str, why: str, seconds: int) -> None:
    tab = _tab_of(session)
    if isinstance(tab, SessionNotFound):
        return
    try:
        _ = subprocess.run(session_send.send_argv("--to", f"session:{tab.session_id}", "--from", "shutdown",
            "--text", f"Account move in {seconds} seconds: {why}. You will resume on {target}; continue your work and workers.",
            urgent=False),
            capture_output=True, timeout=_WARN_SEND_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        limit_stops.record(limit_stops.CodeLimit("scripts/agents/stop_resume.py _WARN_SEND_SECONDS"),
                           _WARN_SEND_SECONDS, f"account move warning to {session}")
        raise


def _journal_source_for_home(home: Path) -> moves.HistoricalAccountLabel:
    account = note_file.parse_account_label(home.name.removeprefix("."))
    return account.label if isinstance(account, note_file.NumberedAccountLabel) else moves.HomeAccountUnresolved(home)


def _prepare_move_request(reference: str, plan: MoveStopTarget, target: str, why: str, cause: moves.MoveCause,
                          observed_source: str, names: LaunchNames, batch: MoveBatch) -> PreparedMoveRequest:
    """Save a paused director's source and build the move journal request."""
    source = plan.source.session.account if isinstance(plan.source, LiveMoveSource) else observed_source
    row = plan.member.staff_row(names.tab_record)
    identity = plan.identity
    label = note_file.parse_account_label(target)
    if not isinstance(label, note_file.NumberedAccountLabel):
        raise ValueError(f"invalid move target: {target}")
    tool = label.tool
    source_home: staff.SessionHome | staff.HomeUnknown = staff.HomeUnknown()
    if row is not None and base_kind(row.kind) in ("unit", "showrunner") and isinstance(row.paused, staff.Paused):
        current = moves.read_latest_request(identity)
        if not isinstance(current, moves.LatestMoveRequest) or current.request_id != batch.request_id:
            raise MoveRequestRefused("another request owns the move")
        if not source:
            source = current.source_account
            if isinstance(home_record := row.home, staff.SessionHome):
                home = home_record.path
                home_label = accounts.codex_home_label(home) if tool == "codex" else accounts.claude_config_label(home)
                if home_label and (not source or home_label != label.label):
                    source = home_label
                    source_home = home_record
        if source != current.source_account and not moves.record_move_source(
                identity, batch.request_id, source):
            raise MoveRequestRefused("another request owns the move")
    elif not source:
        if identity in batch.saved_retries:
            current = moves.read_latest_request(identity)
            if isinstance(current, moves.LatestMoveRequest) and current.request_id == batch.request_id:
                source = current.source_account
        if not source:
            entries = [entry for entry in names.history if pane_launch.reference_id(entry) in
                       (identity, row.id if row is not None else identity) or entry.get("name") == reference]
            saved = max(entries, key=lambda entry: entry["written_at"], default=None)
            directory = pane_launch.config_home(saved if saved is not None else {"session_id": identity}, record=names.tab_record)
            source_home = directory
            if isinstance(directory, staff.HomeUnknown):
                print(f"anomaly: {identity}: session home is unknown; retain the normal source account", file=sys.stderr)
    if isinstance(source_home, staff.SessionHome):
        previous = _journal_source_for_home(source_home.path)
        if not source and isinstance(previous, str):
            source = previous
    else:
        previous = source if source and source != "default" else moves.HomeAccountUnresolved(Path.home() / f".{tool}")
    journal: moves.RequestedMove = {"kind": "requested", "at": datetime.now(timezone.utc).isoformat(),
        "move_id": uuid4().hex, "tool": tool, "subject": f"{identity}: {row.name}" if row is not None else reference,
        "from": previous, "to": target, "why": why, "window": "unknown", "cause": cause,
        "scope": "session" if batch.intent is moves.ExplicitMoveTarget.REQUESTED_ACCOUNT else "group"}
    return PreparedMoveRequest(journal, source)


def _record_move_outcome(request: moves.RequestedMove, result: ClaudeUp | StopFailed | SessionNotFound | ResumePending) -> None:
    """Record one final outcome without losing the batch results."""
    try:
        entry: moves.ConfirmedMove | moves.FailedMove
        if isinstance(result, ClaudeUp):
            entry = moves.confirmed_session_move(request)
        else:
            reason = f"{result.name}: session not found" if isinstance(result, SessionNotFound) else result.reason
            entry = moves.FailedMove(kind="failed", at=datetime.now(timezone.utc).isoformat(),
                move_id=request["move_id"], tool=request["tool"], subject=request["subject"], reason=reason)
        moves.append_move(entry)
    except Exception as error:
        identity = result.name if isinstance(result, SessionNotFound) else result.session_id
        print(f"{identity}: move log anomaly: {error}", file=sys.stderr)


def _process_absence_proved(pid: int, deadline: float) -> bool:
    """Check for an absent PID before the deadline."""
    if time.monotonic() >= deadline:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return time.monotonic() < deadline
    except PermissionError:
        pass
    return False


def _confirm_move_stay(result: ClaudeUp, live: sessions.LiveSessionProcess, deadline: float,
                       requester: str, why: str) -> ClaudeUp | ResumeFailed:
    """Check whether the confirmed process stays live."""
    identity = result.session_id
    try:
        started = live.started if isinstance(live.started, str) else session_records.process_start_before(live.pid, deadline)
        if started:
            failure = _check_stay(identity, result.pane_id, result.account, live.pid, started, requester, why)
            return ResumeFailed(identity, failure) if failure else result
        if not _process_absence_proved(live.pid, deadline):
            print(f"{identity}: move confirmation anomaly: process start is unavailable for pid {live.pid}", file=sys.stderr)
            return result
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"{identity}: move confirmation anomaly: {error}", file=sys.stderr)
        return result
    failure = _early_exit(identity, result.pane_id, result.account, 0.0, requester=requester, why=why)
    return ResumeFailed(identity, failure)


def _confirm_move_start(result: ClaudeUp, requester: str, why: str) -> ClaudeUp | ResumeFailed:
    """Keep the existing stay observation inside the move's outcome."""
    identity = result.session_id
    account = note_file.parse_account_label(result.account)
    if isinstance(account, note_file.NumberedAccountLabel) and account.tool == "codex":
        observed = running_on_account(identity, result.pane_id, kind="codex")
        if isinstance(observed, ClaudeUp) and observed.account == result.account and isinstance(observed.pid, int):
            return _confirm_move_stay(result, sessions.LiveSessionProcess(observed.pid),
                                      worker_lifecycle.effective_deadline(), requester, why)
        reason = (observed.reason if isinstance(observed, ResumeFailed) else
                  f"Codex did not start on {result.account}")
        failure = _early_exit(identity, result.pane_id, result.account, 0.0,
                              requester=requester, why=why, failure=reason)
        return ResumeFailed(identity, failure)
    scope = _move_resume.get()
    process: sessions.LiveSessionProcess | ResumeProcessUnproved = _RESUME_PROCESS_UNPROVED
    proved = False
    if isinstance(result.pid, int):
        if isinstance(scope, MoveResume) and isinstance(scope.process, sessions.LiveSessionProcess) and scope.process.pid == result.pid:
            process = scope.process
            proved = True
        else:
            process = sessions.LiveSessionProcess(result.pid)
    deadline = math.inf
    try:
        with worker_lifecycle.operation_deadline(timeout=conf.read("shutdown").number("start_seconds")) as deadline:
            live = _resume_liveness(identity, process=process)
    except (OSError, ValueError) as error:
        live = sessions.SessionLivenessUnknown(str(error))
    if isinstance(live, sessions.SessionLivenessUnknown):
        if proved:
            print(f"{identity}: move confirmation anomaly: {live.reason}", file=sys.stderr)
            return result
        return ResumeFailed(identity, live.reason)
    if isinstance(live, sessions.LiveSessionProcess):
        if isinstance(scope, MoveResume) and scope.attempt is not None and scope.attempt.turn is not None:
            return result  # The member checks the turn after it releases the row.
        return _confirm_move_stay(result, live, deadline, requester, why)
    failure = _early_exit(identity, result.pane_id, result.account, 0.0, requester=requester, why=why)
    return ResumeFailed(identity, failure) if failure else result


def _prove_unit_move(result: ClaudeUp, target: str, process: sessions.LiveSessionProcess,
                     attempt: MoveStopAttempt) -> ClaudeUp | ResumeFailed | MoveTargetNotReached:
    identity = result.session_id
    advice = _move_retry_advice(attempt.retry_command)
    live = (_resume_liveness(identity, process=process) if isinstance(process.started, str)
            else _resume_liveness(identity))
    if not isinstance(live, sessions.LiveSessionProcess):
        reason = live.reason if isinstance(live, sessions.SessionLivenessUnknown) else "The destination process is unavailable."
        return ResumeFailed(identity, reason + advice)
    observed = _claude_live_account(identity, result.pane_id, live, capture_generation=True)
    if isinstance(observed, ResumeFailed):
        return ResumeFailed(identity, f"The session is live. {observed.reason}." + advice)
    source = attempt.target.source
    if isinstance(source, LiveMoveSource) and (source.pid, source.started) == (observed.pid, observed.started):
        return ResumeFailed(identity, "The source process still runs." + advice)
    if process.pid != observed.pid or isinstance(process.started, str) and process.started != observed.started:
        return ResumeFailed(identity, "The destination process generation changed." + advice)
    if observed.session.account != target:
        reason = f"The session runs on {observed.session.account}. The requested account is {target}."
        if attempt.retry_command == moves.RETRY_COMMAND:
            advice = _move_retry_advice(moves.batch_move_command(identity, target, user_command=True))
        return MoveTargetNotReached(identity, reason + advice, observed.session.account)
    if attempt.command_at is not None:
        started_at = accounts.session_started_at(observed.pid, observed.started)
        if isinstance(started_at, datetime):
            attempt.step_times[moves.MoveStep.NATIVE_START] = max(0.0, (started_at - attempt.command_at).total_seconds())
    return replace(result, account=target, pid=observed.pid)


def _continue_account_copy(client: herdr.Herdr, result: ClaudeUp) -> ClaudeUp:
    """Select only the copy option on the visible Claude account screen."""
    if not result.account.startswith("claude") or not result.pane_id:
        return result
    question = "This session belongs to another account"
    try:
        screen = herdr.plain_screen(client.run("pane", "read", result.pane_id, "--source", "visible"))
        if question not in screen:
            return result
        menu = screen.rpartition(question)[2].partition("enter to confirm")[0]
        _, cursor, options = menu.partition("❯")
        if not cursor:
            return result
        lines = (line.strip() for line in options.splitlines() if line.strip())
        for steps, option in enumerate(lines):
            if re.fullmatch(r"(?:\d+\.\s+)?Copy to .+ and continue", option):
                break
        else:
            return result
        client.send_keys(result.pane_id, *("down",) * steps, "enter",
                         target=result.session_id, expected_text=question)
        row = staff.initial_snapshot().by_current_session(result.session_id)
        if row is not None:
            return replace(result, session_id=staff_session_identity.rebind_copy(row).current_session)
    except (OSError, ValueError, herdr_types.HerdrFailure, staff.StaffRefused, staff.StaffNotFound):
        print(f"{result.session_id}: could not confirm the Claude account copy", file=sys.stderr)
    return result


def _resume_move(identity: str, target: str, requester: str, why: str, began: float,
                 client: herdr.Herdr, deadline: float) -> ResumeResult | MoveTargetNotReached:
    scope = _move_resume.get()
    move = scope if isinstance(scope, MoveResume) else MoveResume("")
    token = _move_resume.set(move)
    try:
        with operation_deadline.within(deadline):
            try:
                if move.defer_worker_restore:
                    result = resume(identity, why=why, to=target, requester=requester, keep_workers=True, client=client)
                else:
                    result = (resume(identity, why=why, to=target, requester=requester, client=client) if requester else
                              resume(identity, why=why, to=target, client=client))
            except MoveRegistrationTimeout as error:
                return RegistrationUnconfirmed(identity, str(error))
            except Exception as error:
                result = ResumeFailed(identity, str(error))
            if isinstance(result, ClaudeUp):
                if move.checked_takeover and result.account != target:
                    reason = (f"The director session {result.session_id} runs on {result.account}. "
                              + f"The requested account is {target}.")
                    return MoveTargetNotReached(identity, reason, result.account)
                result = replace(result, elapsed_seconds=monotonic() - began)
                if move.attempt is not None and move.attempt.launched is not None:
                    confirmed = _prove_unit_move(result, target, move.attempt.launched, move.attempt)
                else:
                    confirmed = _confirm_move_start(result, requester, why)
                return _continue_account_copy(client, confirmed) if isinstance(confirmed, ClaudeUp) else confirmed
        if isinstance(result, PauseMovePromptRefused) or (move.attempt is not None and move.attempt.launched is not None):
            return result
        reason = "session has no tab after stop" if isinstance(result, SessionNotFound) else result.reason
        _ = _early_exit(identity, "", target, 0.0, requester=requester, why=why, failure=reason)
        return result
    finally:
        _move_resume.reset(token)


_NO_RESTART_PROOF = "the move cannot prove that it can start the unit again"


def _unit_restart_refusals(plans: Mapping[str, MoveStopTarget], record: StaffSnapshot, *,
                           read_owners: Callable[[], unit_lookup.LabeledProductions] | None = None) -> dict[str, StopFailed]:
    """Refuse to stop a live unit without the evidence to start it again."""
    from scripts.production import unit_lookup

    units = {session: (plan, row) for session, plan in plans.items()
             if isinstance(plan.source, LiveMoveSource)
             and (row := plan.member.staff_row(record)) is not None and base_kind(row.kind) == "unit"}
    if not units:
        return {}
    try:
        with herdr.process_action():
            found = unit_lookup.every_labeled_session() if read_owners is None else read_owners()
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        return {session: StopFailed(plan.identity, f"{_NO_RESTART_PROOF}: {error}")
                for session, (plan, _row) in units.items()}
    refusals: dict[str, StopFailed] = {}
    for session, (plan, row) in units.items():
        parent = record.parent_of(row)
        owner = (found.checked_unit(parent.name, row.name) if parent is not None
                 else unit_lookup.UnknownUnit("the unit has no staff parent"))
        reason = (found.failures[0] if found.failures else owner.reason
                  if isinstance(owner, unit_lookup.UnknownUnit) and not isinstance(owner, unit_lookup.NonAgentPaneHolders)
                  else "")
        if reason:
            refusals[session] = StopFailed(plan.identity, f"{_NO_RESTART_PROOF}: {reason}")
    return refusals


def _owns_detached_request(identity: str, request_id: str) -> bool:
    return _is_request(moves.read_latest_request(identity), request_id)


def _is_request(current: moves.LatestMoveRequest | moves.NoLatestMoveRequest, request_id: str) -> bool:
    return isinstance(current, moves.LatestMoveRequest) and current.request_id == request_id


def _retry_batch_arguments(reference: str, destination: str | moves.FollowGroupAccount) -> list[str]:
    return _with_options(moves.batch_move_arguments(reference, destination, user_command=True), "--why", _MOVE_RETRY_REASON)


def _move_lock_command(batch: MoveBatch, identity: str, target: str) -> str:
    if not identity:
        return ""
    if (retry := batch.saved_retries.get(identity)) is not None and (
            identity not in batch.claimed or retry.request_id == batch.request_id):
        return f"{moves.RETRY_COMMAND} {shlex.join([retry.request_id, identity])}"
    if isinstance(batch.origin, NewMoveRequest) or (batch.user_command and isinstance(batch.origin, DetachedMoveRequest)):
        destination = batch.intent if isinstance(batch.intent, moves.FollowGroupAccount) else target
        if batch.is_retry(identity):
            arguments = _retry_batch_arguments(identity, destination)
            if batch.intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT:
                arguments = _with_options(arguments, "--explicit-group-scope")
            return f"{moves.MOVE_COMMAND} {shlex.join(arguments)}"
        return moves.batch_move_command(identity, destination, user_command=batch.user_command)
    return moves.RETRY_COMMAND


def _move_retry_advice(command: str) -> str:
    return f" Run again: {command}" if command else ""


def _move_claim(batch: MoveBatch, target: str) -> moves.LatestMoveRequest:
    destination = f"group:{batch.intent.group}" if isinstance(batch.intent, moves.FollowGroupAccount) else target
    return moves.LatestMoveRequest(batch.request_id, destination,
                                   explicit_group_scope=batch.intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT,
                                   owner=_own_claim_owner() if batch.user_command else None)


def _saved_retry_was_replaced(batch: MoveBatch, identity: str,
                              current: moves.LatestMoveRequest | moves.NoLatestMoveRequest) -> bool:
    retry = batch.saved_retries.get(identity)
    return retry is not None and (not isinstance(current, moves.LatestMoveRequest) or (
        current.request_id != batch.request_id and moves.SavedMoveRequestKey.from_request(current) != retry))


def _claim_with_saved_source(batch: MoveBatch, identity: str, claim: moves.LatestMoveRequest,
                             current: moves.LatestMoveRequest | moves.NoLatestMoveRequest) -> moves.LatestMoveRequest:
    if isinstance(current, moves.LatestMoveRequest) and (
            current.request_id == claim.request_id or identity in batch.saved_retries
            or (current.target == claim.target and current.explicit_group_scope == claim.explicit_group_scope)):
        return replace(claim, source_account=current.source_account)
    return claim


@contextmanager
def _group_claim_lock(batch: MoveBatch) -> Generator[None]:
    intent = batch.intent
    if isinstance(intent, moves.SelectedGroupMove) and role_map.is_role_map_host():
        with moves.group_signal_fence(intent.group), moves.claim_lock():
            if _group_stop_requested(batch):
                raise moves.GroupAdmissionClosed(moves.USER_STOP_REASON)
            yield
    else:
        with moves.claim_lock():
            yield


def _newer_mac_request(batch: MoveBatch, identity: str,
                       current: moves.LatestMoveRequest | moves.NoLatestMoveRequest) -> bool:
    """Keep a newer recovery request if the host stops this batch during a Mac claim."""
    if (not isinstance(batch.intent, moves.SelectedGroupMove) or role_map.is_role_map_host()
            or not isinstance(batch.progress, MoveBatchProgress) or not isinstance(current, moves.LatestMoveRequest)
            or current.request_id == batch.request_id or moves.claim_is_live(current)):
        return False
    written = moves.latest_request_path(identity).stat().st_mtime
    return written > batch.progress.record.progress.started.timestamp()


@cache
def _own_claim_owner() -> moves.ClaimOwner:
    return moves.own_claim_owner()


@dataclass(frozen=True)
class SlotLockHolder:
    key: str


@dataclass(frozen=True)
class RestartRowHolder:
    """A restart claims the row between stop and start."""


@dataclass(frozen=True)
class QueueClaim:
    """A move claim can hold a queue position without holding a lock."""


@dataclass(frozen=True)
class UnprovedRowHolder:
    """The row operation refused without naming a lock."""


@dataclass(frozen=True)
class RowHeld:
    session: str
    member: ResolvedMoveMember
    identity: str
    reason: str
    holder: str
    blocker: SlotLockHolder | RestartRowHolder | QueueClaim | UnprovedRowHolder


def _waiting_job(row: RowHeld) -> str:
    """Keep the job name without its path or arguments."""
    if isinstance(row.blocker, RestartRowHolder):
        return "restart"
    if isinstance(row.blocker, QueueClaim):
        return "the earlier move"
    command = row.holder.partition(": ")[2] if row.holder.startswith("pid ") else row.holder
    try:
        arguments = shlex.split(command)
    except ValueError:
        arguments = []
    if not arguments:
        return "another job"
    if any(Path(argument).name == "herdr_upkeep.py" for argument in arguments):
        return "the check of the session tabs"
    name = Path(arguments[0]).name
    if name in ("stop_resume.py", "agents"):
        return _holder_operation(command)
    return Path(name).stem.replace("_", " ").replace("-", " ") or "another job"


def _show_row_wait(batch: MoveBatch, row: RowHeld, account: str) -> None:
    state = moves.MemberWaiting(datetime.now(timezone.utc), _waiting_job(row), account)
    _write_move_progress(batch, row.session, state)


def _hold_row(session: str, member: ResolvedMoveMember, identity: str, target: str, reason: str, holder: str,
              blocker: SlotLockHolder | RestartRowHolder | QueueClaim | UnprovedRowHolder, *, row_locked: bool = False
              ) -> RowHeld | moves.MoveSuperseded | moves.MoveStoppedByUser:
    """Keep a busy row in this batch. A hand move has priority."""
    batch = _move_batch.get()
    batch.native_sessions[session] = identity
    held = RowHeld(session, member, identity, reason, holder, blocker)
    retry = batch.origin
    if batch.preserves_saved_request():
        return held
    began = monotonic()
    claim = _move_claim(batch, target)
    try:
        if batch.automatic:
            with _group_claim_lock(batch):
                current = moves.read_latest_request(identity)
                if (moves.hand_move_ahead(identity, batch.request_id) is not None
                        or isinstance(current, moves.LatestMoveRequest) and moves.claim_is_live(current)
                        or _newer_mac_request(batch, identity, current)):
                    return moves.MoveSuperseded(identity)
                if batch.transfer_held:
                    moves.write_latest_request(identity, _claim_with_saved_source(batch, identity, claim, current),
                                               name=member.name)
            return held
        if identity in batch.claimed:
            return held if _owns_detached_request(identity, batch.request_id) else moves.MoveSuperseded(identity)
        # The child takes the claim of its parent before it waits.
        if isinstance(retry, DetachedMoveRequest) and not moves.set_claim_owner(identity, batch.request_id, _own_claim_owner()):
            return moves.MoveSuperseded(identity)
        with _group_claim_lock(batch):
            current = moves.read_latest_request(identity)
            if moves.hand_move_ahead(identity, batch.request_id) is not None:
                return held
            if isinstance(current, moves.LatestMoveRequest) and current.request_id != batch.request_id and moves.claim_is_live(current):
                return held
            if _saved_retry_was_replaced(batch, identity, current):
                return moves.MoveSuperseded(identity)
            if _newer_mac_request(batch, identity, current):
                return moves.MoveSuperseded(identity)
            saved = batch.saved_retries.get(identity)
            if saved is not None and saved.request_id == batch.request_id:
                batch.claimed.add(identity)
                return held
            if (not row_locked and isinstance(current, moves.LatestMoveRequest)
                    and current.request_id != claim.request_id
                    and (current.target == claim.target or identity in batch.saved_retries)):
                # Keep the saved scope until this move takes the row.
                # The hand queue transfers the place to a child.
                return held
            name = (retry.member.name if isinstance(retry, moves.PendingMoveRequest)
                    and isinstance(member.owner, pane_launch.NativeLaunchReference) else member.name)
            moves.write_latest_request(identity, _claim_with_saved_source(batch, identity, claim, current),
                                       name=name)
        batch.record_member_step(session, moves.MoveStep.CLAIM, began)
        batch.claimed.add(identity)
    except moves.GroupAdmissionClosed:
        _remove_latest_move(identity, batch.request_id)
        return moves.MoveStoppedByUser(identity)
    except (OSError, ValueError) as error:
        print(f"{identity}: cannot write or read the move request before the row is free: {error}", file=sys.stderr)
    return held


def _restart_holds(row_id: str) -> bool:
    """A restart holds each row in its record from the stop to the start, also in the gap where it holds no row lock."""
    return shutdown_record.active() and row_id in shutdown_record.read()


def _restart_held_row(session: str, member: ResolvedMoveMember, identity: str, target: str, *, user_command: bool
                      ) -> RowHeld | moves.MoveSuperseded | moves.MoveStoppedByUser | moves.MoveInProgress | moves.MoveWaitingForRow:
    reason = "a restart holds this row"
    if user_command:
        row_id = member.row_key
        try:
            holders = shutdown_record.restart_holders(row_id)
        except OSError:
            holders = []
        named = ", ".join(holder.description for holder in holders)
        return _hold_row(session, member, identity, target, reason, named, RestartRowHolder())
    return _held_row_result(session, member, identity, target, reason, "")


def _end_user_claims(held: Mapping[str, RowHeld]) -> None:
    """End each claim when the user command ends.

    Remove a new request if the command did not take its row.
    Clear the owner of every other request so that the user can retry it.
    """
    batch = _move_batch.get()
    untaken = {row.identity for row in held.values()}
    for identity in sorted(batch.claimed):
        try:
            retry = batch.saved_retries.get(identity)
            if identity in untaken and (retry is None or retry.request_id != batch.request_id):
                moves.remove_latest_request(identity, batch.request_id)
            else:
                _ = moves.set_claim_owner(identity, batch.request_id, None)
        except (OSError, ValueError) as error:
            print(f"{identity}: cannot end the move request: {error}", file=sys.stderr)
    for identity in sorted(batch.queued):
        _leave_hand_queue(batch, identity)


def _leave_hand_queue(batch: MoveBatch, identity: str) -> None:
    try:
        moves.end_hand_move(identity, batch.request_id)
        batch.queued.discard(identity)
    except (OSError, ValueError) as error:
        print(f"{identity}: cannot leave the hand move queue: {error}", file=sys.stderr)


def _await_row_operation(deadline: float) -> bool:
    """Wait one poll, up to the move deadline."""
    remaining = deadline - monotonic()
    if remaining > 0:
        time.sleep(min(_ROW_POLL_SECONDS, remaining))
    return monotonic() < deadline


def _held_row_result(session: str, member: ResolvedMoveMember, identity: str, target: str, reason: str, holder: str
                     ) -> moves.MoveInProgress | moves.MoveWaitingForRow:
    batch = _move_batch.get()
    command = _move_lock_command(batch, identity, target)
    active = staff.row_activity(member.row_key)
    if isinstance(active, staff.RowMoving):
        try:
            account = (accounts.current_move_account(batch.intent.group)
                       if isinstance(batch.intent, moves.FollowGroupAccount) else target)
        except (OSError, ValueError, subprocess.SubprocessError):
            return moves.MoveWaitingForRow(session, reason, command)
        if active.target == account:
            return moves.MoveInProgress(session, account, command)
    busy = f"another operation holds this row ({holder})" if holder else reason
    return moves.MoveWaitingForRow(session, reason if isinstance(active, staff.RowAvailable) else busy, command)


def _lock_move_row(session: str, target: str, cleanup: ExitStack, admitted: Mapping[str, LockedMoveRow], *,
                   user_command: bool) -> LockedMoveRow | RowHeld | MoveResult:
    batch = _move_batch.get()
    member = batch.members[session]
    if member.row_key in admitted:
        previous = admitted[member.row_key]
        batch.members[session] = previous.member
        return previous
    lock = cleanup.enter_context(ExitStack())
    identity = member.reference
    detached = batch.origin
    try:
        owner = None
        if isinstance(member.owner, pane_launch.StaffLaunchReference):
            owner = member.staff_row(staff.initial_snapshot())
            if owner is None:
                return StopFailed(member.reference, "staff member is unavailable")
            owner = staff_session_identity.rebind_copy(owner, entries=batch.launch_entries)
            identity = str(owner.current_session)
        if batch.needs_transferred_claim() and not _owns_detached_request(identity, batch.request_id):
            if not user_command or not moves.hand_move_is_queued(identity, batch.request_id):
                return moves.MoveSuperseded(identity)
        if user_command and identity not in batch.queued:
            retry: moves.SavedMoveRequestKey | moves.NoSavedMoveRetry = moves.NoSavedMoveRetry()
            if isinstance(detached, moves.PendingMoveRequest):
                if detached.member.reference != identity:
                    return moves.MoveSuperseded(identity)
                retry = moves.SavedMoveRequestKey.from_request(detached.request)
            queued_retry = moves.queue_hand_move(identity, batch.request_id, _own_claim_owner(), retry=retry)
            if isinstance(queued_retry, moves.SavedMoveRequestKey):
                batch.saved_retries[identity] = queued_retry
            batch.queued.add(identity)
            if (owner is not None and batch.intent is moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
                    and not batch.is_retry(identity)):
                superseded = moves.supersede_group_member_move(owner.id, identity)
                if isinstance(superseded, moves.MemberMoveRequest) and isinstance(superseded.driver, moves.NativeGroupMove):
                    batch.superseded_groups[identity] = superseded
        if not user_command and owner is not None and _restart_holds(str(owner.id)):
            return _restart_held_row(session, member, identity, target, user_command=user_command)
        record = lock.enter_context(staff.session_operation(identity, native_key=moves.native_row_key(identity)))
        current = record.by_current_session(identity)
        if owner is not None and (current is None or current.id != owner.id):
            lock.close()
            return moves.MoveWaitingForRow(session, "the move owner changed while acquiring its row",
                                           _move_lock_command(batch, identity, target))
        if current is not None:
            member = _staff_move_member(current.id, record)
        if current is not None:
            if _restart_holds(str(current.id)):
                lock.close()
                return _restart_held_row(session, member, identity, target, user_command=user_command)
        if user_command:
            with moves.claim_lock():
                earlier = moves.hand_move_ahead(identity, batch.request_id)
                claim = moves.read_latest_request(identity)
                if (earlier is None and isinstance(claim, moves.LatestMoveRequest) and claim.request_id != batch.request_id
                        and moves.claim_is_live(claim)):
                    earlier = claim.owner
            if earlier is not None:
                lock.close()
                batch.native_sessions[session] = identity
                return RowHeld(session, member, identity, "an older hand move still holds its claim",
                               f"pid {earlier.pid}: hand move", QueueClaim())
            if batch.needs_transferred_claim() and not _owns_detached_request(identity, batch.request_id):
                claim_result = _hold_row(session, member, identity, target, "the hand move claim is pending", "",
                                         QueueClaim(), row_locked=True)
                if not isinstance(claim_result, RowHeld) or identity not in batch.claimed:
                    lock.close()
                    return claim_result
        batch.members[session] = member
        batch.native_sessions[session] = identity
        return LockedMoveRow(session, member, identity, lock)
    except staff.StaffRefused as error:
        lock.close()
        superseded = batch.superseded_groups.get(identity)
        if superseded is not None:
            activity = staff.row_activity(member.row_key)
            if isinstance(activity, staff.RowMoving) and activity.target == superseded.account:
                try:
                    _ = lock.enter_context(staff.slot_operation(moves.native_row_key("hand:" + identity), member.name, join=False))
                    if moves.hand_move_ahead(identity, batch.request_id) is None:
                        batch.native_sessions[session] = identity
                        return LockedMoveRow(session, member, identity, lock, took_group_claim=True)
                except staff.StaffRefused:
                    pass
                lock.close()
        if batch.needs_transferred_claim():
            try:
                if (not _owns_detached_request(identity, batch.request_id)
                        and not (user_command and moves.hand_move_is_queued(identity, batch.request_id))):
                    return moves.MoveSuperseded(identity)
            except (OSError, ValueError) as read_error:
                return StopFailed(identity, str(read_error))
        if user_command or (batch.automatic and isinstance(error, staff.StaffSlotBusy)
                            and not isinstance(staff.row_activity(member.row_key), staff.RowMoving)):
            blocker = SlotLockHolder(error.slot_key) if error.slot_key else UnprovedRowHolder()
            return _hold_row(session, member, identity, target, str(error), error.holder, blocker)
        return _held_row_result(session, member, identity, target, str(error), error.holder)
    except (OSError, ValueError, herdr_types.HerdrFailure, staff.StaffNotFound) as error:
        lock.close()
        return StopFailed(session, str(error))


def _native_move_member(reference: str, entries: Mapping[str, pane_record.PaneLaunch], *,
                        owner: StaffRow | None = None) -> ResolvedMoveMember:
    saved = max((entry for entry in entries.values() if pane_launch.reference_id(entry) == reference),
                key=lambda entry: entry["written_at"], default=None)
    name: object = owner.name if owner is not None else (saved.get("name") if saved is not None else None)
    return ResolvedMoveMember(pane_launch.NativeLaunchReference(reference), name if isinstance(name, str) else "",
                              test_member=owner is not None and is_test_kind(owner.kind))


def _staff_move_member(identity: staff.StaffId, record: StaffSnapshot) -> ResolvedMoveMember:
    row = record.by_id(identity)
    return ResolvedMoveMember(pane_launch.StaffLaunchReference(identity), record.qualified_name(row) if row else "",
                              test_member=row is not None and is_test_kind(row.kind))


def _batch_member(reference: str, record: StaffSnapshot,
                  entries: Mapping[str, pane_record.PaneLaunch]) -> ResolvedMoveMember:
    if (row := record.by_member_reference(reference)) is None:
        named = [row for row in record.rows if row.name == reference]
        row = named[0] if len(named) == 1 else None
    if row is not None:
        return _staff_move_member(row.id, record)
    named = pane_launch.named_references(reference, record, entries)
    if len(named) == 1 and isinstance(native := next(iter(named)), pane_launch.NativeLaunchReference):
        return _native_move_member(native.session, entries)
    return ResolvedMoveMember(pane_launch.NativeLaunchReference(reference), "")


def _is_test_move_reference(record: StaffSnapshot, reference: str) -> bool:
    row = record.by_member_reference(reference)
    return row is not None and is_test_kind(row.kind)


def _begin_move_progress(batch: MoveBatch, record: StaffSnapshot, entries: Mapping[str, pane_record.PaneLaunch],
                         cause: moves.MoveCause, why: str, *, request_only: bool = False) -> None:
    if isinstance(batch.origin, DetachedScheduledMove):
        began = monotonic()
        tracked = moves.read_tracked_move(batch.request_id)
        elapsed = monotonic() - began
        if (tracked.owner != _own_claim_owner() or not isinstance(tracked.ended, moves.MoveNotEnded)
                or not tracked.progress.active):
            raise ValueError("the scheduled move no longer owns its batch")
        references = {session: member.reference for session, member in batch.members.items()}
        saved = tracked.progress
        live_members = tuple(member for member in saved.members if not _is_test_move_reference(record, member.member.reference))
        if live_members != saved.members:
            tracked = replace(tracked, progress=replace(saved, members=live_members))
            _publish_move_progress(tracked)
        if moves.MoveStep.TRIGGER_TO_ADMISSION in saved.step_times:
            batch.admitted_at = batch.origin.triggered_at + saved.step_times[moves.MoveStep.TRIGGER_TO_ADMISSION]
        batch.progress = MoveBatchProgress(tracked, references)
        batch.progress.record_step(moves.MoveStep.SCHEDULED_PROGRESS_READ, elapsed)
        return
    started = datetime.now(timezone.utc)
    initiator: moves.HandMoveSession | moves.MoveInitiator
    if batch.initiator is moves.MoveInitiator.CONSOLE:
        initiator = batch.initiator
    elif cause != "by hand":
        initiator = moves.MoveInitiator.AUTOMATIC
    elif caller := staff.caller_identity():
        initiator = moves.HandMoveSession(_batch_member(caller, record, entries).name or "unnamed")
    else:
        initiator = moves.MoveInitiator.HAND
    members: dict[str, moves.MoveMemberProgress] = {}
    groups: set[str] = set()
    for session, member in batch.members.items():
        row = record.by_member_reference(member.reference)
        if row is None:
            reference, name = member.reference, member.name
            kind = moves.MoveMemberKind.NATIVE
            groups.add("sessions")
        else:
            reference, name, kind = row.id, record.qualified_name(row), moves.MoveMemberKind.STAFF
            groups.add(row.kind + "s" if row.kind in ("unit", "showrunner", "producer", "worker") else "sessions")
        if request_only and isinstance(batch.intent, moves.FollowGroupAccount):
            name = batch.intent.group
        source = batch.source_accounts.get(session)
        if source is None and isinstance(batch.intent, moves.FollowGroupAccount) and not request_only:
            source = accounts.claude_config_label(row.home.path) if row is not None and isinstance(row.home, staff.SessionHome) else ""
        members[session] = moves.MoveMemberProgress(moves.MoveMember(reference, name or "unnamed session"), moves.MoveQueued(),
                                                   moves.MoveMemberKind.REQUEST if request_only else kind, source)
    group = batch.intent.group if isinstance(batch.intent, moves.FollowGroupAccount) else (
        next(iter(groups)) if len(groups) == 1 else "sessions")
    owner = _own_claim_owner()
    selected = batch.intent if isinstance(batch.intent, moves.SelectedGroupMove) else None
    previous = selected.previous_selection if selected is not None else None
    if selected is not None and previous is None and role_map.is_role_map_host():
        previous = moves.read_previous_selection(selected.group, selected.selection_id)
    references = {session: row.member.reference for session, row in members.items()}
    retry_of = os.environ.pop(_RETRY_BATCH_ENV, "") if batch.is_retry_command and initiator is moves.MoveInitiator.CONSOLE else ""
    progress = moves.MoveProgress(batch.request_id, group, moves.move_destination(batch.target),
                                  moves.move_display_reason(cause, why), initiator, started,
                                  tuple({row.member.reference: row for row in members.values()}.values()), cause=cause,
                                  selection_id=selected.selection_id if selected is not None else "",
                                  stop_allowed=selected is not None, previous_selection=previous, retry_of=retry_of,
                                  step_times=batch.preparation.step_times if batch.preparation is not None else {})
    if batch.preserves_saved_request() or isinstance(batch.origin, DetachedMoveRequest) or (
            isinstance(batch.intent, moves.SelectedGroupMove) and batch.intent.initial_batch):
        try:
            saved = moves.read_tracked_move(batch.request_id).progress
            if batch.preserves_saved_request():
                retried = set(references.values())
                progress = replace(saved, members=tuple(
                    replace(row, state=moves.MoveQueued()) if row.member.reference in retried else row
                    for row in saved.members))
            elif isinstance(batch.origin, DetachedMoveRequest):
                progress = saved
            else:
                progress = replace(progress, started=saved.started, previous_selection=saved.previous_selection or previous,
                                   staged_revision=saved.staged_revision, step_times={**progress.step_times, **saved.step_times})
            if not isinstance(batch.intent, moves.SelectedGroupMove):
                progress = replace(progress, stop_allowed=False, selection_id="")
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as error:
            print(f"shutdown: could not read move progress ({type(error).__name__})", file=sys.stderr)
    batch.progress = MoveBatchProgress(moves.TrackedMove(progress, owner, started), references)
    _publish_move_progress(batch.progress.record)


def _publish_batch_progress(batch: MoveBatch, *, ended: bool = False) -> None:
    writer = batch.progress
    if not isinstance(writer, MoveBatchProgress):
        return
    progress = writer.record.progress
    if batch.member_step_times:
        references = {writer.references[session]: times for session, times in batch.member_step_times.items()
                      if session in writer.references}
        members = tuple(replace(row, step_times={**references[row.member.reference], **row.step_times})
                        if row.member.reference in references else row for row in progress.members)
        batch.member_step_times.clear()
        writer.record = replace(writer.record, progress=replace(progress, members=members))
    _publish_move_progress(writer.record, ended=ended)


def _publish_move_progress(record: moves.TrackedMove, *, ended: bool = False) -> None:
    try:
        if not record.progress.members:
            # No reader accepts a record without members.
            moves.remove_move_progress(record.progress.batch_id)
        elif ended:
            progress = record.progress
            group = moves.claude_move_group(progress.group) if progress.stop_allowed else None
            if group is None:
                moves.finish_move_progress(record)
            else:
                with moves.group_admission_lock(group):
                    current = moves.read_tracked_move(progress.batch_id)
                    if current.owner == record.owner and isinstance(current.ended, moves.MoveNotEnded):
                        accounts.finish_group_batch(group, record)
        else:
            moves.write_move_progress(record)
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError) as error:
        print(f"shutdown: could not write move progress ({type(error).__name__})", file=sys.stderr)


def _take_detached_group_progress(intent: moves.FollowGroupAccount, request_id: str, *,
                                  scheduled_parent: int | None = None) -> None:
    with moves.group_admission_lock(intent.group):
        try:
            record = moves.read_tracked_move(request_id)
        except FileNotFoundError:
            if scheduled_parent is not None:
                raise
            return
        if isinstance(record.ended, datetime):
            raise ValueError("the group move has ended")
        if scheduled_parent is not None:
            progress = record.progress
            if (not isinstance(intent, moves.SelectedGroupMove) or progress.group != intent.group
                    or progress.selection_id != intent.selection_id
                    or progress.initiator is not moves.MoveInitiator.AUTOMATIC
                    or record.owner.pid != scheduled_parent or not progress.active
                    or moves.group_stop_request(intent.group, request_id, intent.selection_id) is not None):
                raise ValueError("the scheduled move is no longer active")
        moves.write_move_progress(replace(record, owner=_own_claim_owner()))


@dataclass(frozen=True)
class MemberStopConfirmed:
    """The member's old session stopped; its start on the target follows."""


MemberProgressResult = (MoveResult | moves.MemberMoving | moves.MemberWaiting | MemberStopConfirmed
                        | accounts.SessionMoveRefused)


def _write_move_progress(batch: MoveBatch, session: str,
                         result: MemberProgressResult, *,
                         confirmed_stopped: bool = False,
                         resume_command: str = "", late_resume: moves.LateResume | None = None) -> None:
    with batch.progress_lock:
        _update_move_progress(batch, session, result, confirmed_stopped=confirmed_stopped,
                              resume_command=resume_command, late_resume=late_resume)


def _update_move_progress(batch: MoveBatch, session: str,
                          result: MemberProgressResult, *,
                          confirmed_stopped: bool, resume_command: str, late_resume: moves.LateResume | None) -> None:
    writer = batch.progress
    if (not isinstance(writer, MoveBatchProgress)
            or isinstance(result, WorkerNeedsPaneMove)
            or isinstance(result, MoveHandedOff) and not isinstance(result, moves.MoveInProgress)):
        return
    progress = writer.record.progress
    reference = writer.references.get(session)
    row = next((row for row in progress.members if row.member.reference == reference), None)
    if row is None or not isinstance(row.state, (moves.MoveQueued, moves.MemberMoving, moves.MemberWaiting)):
        return
    # A retry with its own record keeps its row, because the result replaces the failed row of the first record.
    # A retry in the first record has no other failed row.
    failed_row_elsewhere = batch.is_retry_command and (bool(progress.retry_of) or not batch.preserves_saved_request())
    if isinstance(result, WorkerKeptStopped) and not failed_row_elsewhere:
        # The move started nothing, so it has no result to show for this worker.
        members = tuple(item for item in progress.members if item is not row)
        writer.record = replace(writer.record, progress=replace(progress, members=members), updated=datetime.now(timezone.utc))
        _publish_batch_progress(batch)
        target = batch.destinations.get(session, batch.target)
        if result.saved_account == target:
            moves.settle_failed_rows(row.member.reference, target)
        return
    if isinstance(row.state, moves.MemberWaiting) and isinstance(result, moves.MemberWaiting):
        if row.state.holder == result.holder and row.state.target == result.target:
            return
    if isinstance(result, MemberStopConfirmed):
        if not isinstance(row.state, moves.MemberMoving):
            return
        state: moves.MoveMemberState = replace(row.state, stopped=True)
    elif isinstance(result, (moves.MemberMoving, moves.MemberWaiting)):
        state = result
    else:
        ended = datetime.now(timezone.utc)
        began = row.state.started if isinstance(row.state, (moves.MemberMoving, moves.MemberWaiting)) else progress.started
        elapsed = max(timedelta(), ended - began)
        if isinstance(result, ClaudeUp):
            recovery = batch.recoveries.get(session)
            holder = ""
            if recovery is not None and recovery.outcome is lock_holder.HolderEnd.ENDED:
                holder = "restart" if recovery.holder.restart else _holder_operation(recovery.holder.command)
            if result.start_state is ClaudeStartState.ALREADY_RUNNING:
                state = moves.MemberAlreadyOnTarget(ended, elapsed, result.account)
            else:
                state = moves.MemberMoved(ended, elapsed, holder, moves.move_destination(result.account))
        elif isinstance(result, WorkerKeptStopped):
            state = accounts.retry_without_start_state(result, batch.destinations.get(session, batch.target), began)
        elif isinstance(result, accounts.SessionMoveRefused):
            state = accounts.refused_move_state(result, batch.destinations.get(session, batch.target), began)
        elif isinstance(result, MoveTargetNotReached):
            destination = moves.move_destination(batch.destinations.get(session, batch.target))
            state = moves.MemberRetainedOnAccount(ended, elapsed, moves.move_failure_reason(result.reason),
                                                  destination, account=result.account)
        else:
            failure_kind = moves.MoveFailureKind.OTHER
            if isinstance(result, moves.MoveInProgress):
                reason = "Another move is in progress."
                failure_kind = moves.MoveFailureKind.MOVE_IN_PROGRESS
            elif isinstance(result, SessionNotFound):
                reason = "No saved session was found."
                failure_kind = moves.MoveFailureKind.NO_SAVED_SESSION
            elif isinstance(result, moves.MoveStoppedByUser):
                reason = moves.USER_STOP_REASON
                failure_kind = moves.MoveFailureKind.USER_STOP
            elif isinstance(result, moves.MoveWaitingForRow):
                reason = moves.ROW_HELD_REASON
                failure_kind = moves.MoveFailureKind.ROW_HELD
            else:
                reason = result.reason
                failure_kind = moves.refusal_failure_kind(reason)
            destination = result.account if isinstance(result, ResumePending) else batch.destinations.get(session, batch.target)
            state = moves.MemberMoveFailed(ended, elapsed, moves.move_failure_reason(reason),
                                           moves.move_destination(destination), stopped=confirmed_stopped,
                                           failure_kind=failure_kind, turn_pending=isinstance(result, MoveTurnPending))
    target = moves.move_destination(batch.target)
    source = row.source_account if batch.preserves_saved_request() else batch.source_accounts.get(session, row.source_account)
    updated = replace(progress, target=target if isinstance(target, str) else progress.target,
                      members=tuple(replace(item, state=state, resume_command=resume_command,
                                            late_resume=late_resume if isinstance(result, ResumePending) else None,
                                            waited_for=state.holder if isinstance(state, moves.MemberWaiting) else item.waited_for,
                                            resume_message=moves.MoveResumeMessage.PENDING if resume_command else None,
                                            source_account=source)
                                    if item is row else item for item in progress.members))
    writer.record = replace(writer.record, progress=updated, updated=datetime.now(timezone.utc))
    _publish_batch_progress(batch)


def _record_resume_message(batch: MoveBatch, session: str, message: moves.MoveResumeMessage) -> None:
    with batch.progress_lock:
        writer = batch.progress
        if not isinstance(writer, MoveBatchProgress):
            return
        progress = writer.record.progress
        reference = writer.references.get(session)
        members = tuple(replace(row, resume_message=message,
                                resume_command=row.resume_command if message is moves.MoveResumeMessage.UNCONFIRMED else "")
                        if row.member.reference == reference else row
                        for row in progress.members)
        writer.record = replace(writer.record, progress=replace(progress, members=members),
                                updated=datetime.now(timezone.utc))
        _publish_batch_progress(batch)


def record_refused_hand_move(member: str, target: str, reason: str,
                             intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget,
                             request_only: bool) -> None:
    """Record the command's refusal without opening panes or taking row locks."""
    try:
        record = staff.local_snapshot()
    except (OSError, ValueError):
        record = staff.StaffSnapshot(())
    batch = MoveBatch({member: _batch_member(member, record, {})}, intent, NewMoveRequest(), target)
    _begin_move_progress(batch, record, {}, "by hand", "", request_only=request_only)
    _write_move_progress(batch, member, StopFailed(member, reason))
    _publish_batch_progress(batch, ended=True)


def _try_pending_alert(batch: MoveBatch, entries: Mapping[str, pane_record.PaneLaunch], *,
                       finished: set[str] | None = None) -> None:
    try:
        _alert_pending_moves(batch, entries, finished=finished)
    except Exception as error:
        print(f"shutdown: could not report pending moves: {error}", file=sys.stderr)


def _pending_move_cause(result: MoveResult) -> str:
    if isinstance(result, SessionNotFound):
        return "the session was not found"
    return result.reason if isinstance(result, (StopFailed, ResumePending, ResumeFailed)) else ""


def _alert_pending_moves(batch: MoveBatch, entries: Mapping[str, pane_record.PaneLaunch], *,
                         finished: set[str] | None = None) -> None:
    from scripts.accounts import move_faults

    probes = {pane_launch.reference_id(entry) for entry in entries.values() if entry["environment"].get(PROBE_ENV) == "1"}
    admission_closed = False
    if batch.failed_before_claim and isinstance(batch.intent, moves.SelectedGroupMove):
        try:
            accounts.check_group_admission(batch.intent, batch.request_id)
        except moves.GroupAdmissionClosed:
            admission_closed = True
        except Exception as error:
            print(f"shutdown: could not report pending moves: {error}", file=sys.stderr)
    pending: dict[str, str] = {}
    tests: dict[str, str] = {}
    for session, result in batch.results.copy().items():
        if session in batch.alerted or (finished is not None and session not in finished):
            continue
        if isinstance(result, (ClaudeUp, MoveHandedOff, moves.MoveSuperseded, moves.MoveWaitingForRow, moves.MoveStoppedByUser)):
            continue
        if session in batch.recovering:
            continue
        member = batch.members[session]
        identity = batch.native_sessions.get(session, batch.failed_before_claim.get(session))
        if identity is None or member.reference in probes or identity in probes or session in probes:
            continue
        try:
            if session in batch.failed_before_claim:
                if admission_closed or moves.move_holds_session(identity, except_request=batch.request_id):
                    continue
            else:
                current = moves.read_latest_request(identity)
                if not isinstance(current, moves.LatestMoveRequest) or current.request_id != batch.request_id:
                    continue
        except (OSError, ValueError) as error:
            if session not in batch.failed_before_claim:
                continue
            print(f"shutdown: could not report pending moves: {error}", file=sys.stderr)
        test = member.test_member or is_test_role(member.name.rsplit("/", 1)[-1])
        fallback = session if session in batch.failed_before_claim else "unnamed session"
        (tests if test else pending)[session] = member.name or fallback
    retry = f"Retry pending moves on {remote.local_machine()} with `{moves.RETRY_COMMAND}`."
    group = batch.intent.group if isinstance(batch.intent, moves.FollowGroupAccount) else ""
    destination = f"for {group}" if group else f"to {batch.target}"
    if tests:
        text = f"These test sessions did not finish their move {destination}: {', '.join(tests.values())}."
        if tests.keys() - batch.failed_before_claim.keys():
            text += f" {retry}"
        members = sha256("\0".join(sorted(tests)).encode()).hexdigest()
        if _send_test_notice(text, f"account-move:{batch.request_id}:{members}"):
            batch.alerted.update(tests)
    if not pending:
        return
    causes: dict[str, list[str]] = {}
    ordered = sorted(pending.items(), key=lambda item: item[1])
    for session, name in ordered:
        causes.setdefault(_pending_move_cause(batch.results[session]), []).append(name)
    known = {cause: names for cause, names in causes.items() if cause}
    cause = (next(iter(known)) if len(known) == len(causes) == 1 else
             "; ".join(f"{', '.join(names)}: {reason}" for reason, names in known.items()))
    fault = move_faults.MoveFault(
        "these sessions did not finish their move.", cause,
        retry if pending.keys() - batch.failed_before_claim.keys() else "", group=group,
        accounts_to_leave=tuple(sorted({label for session in pending if (label := batch.source_accounts.get(session))})),
        next_account=batch.target, sessions=tuple(name for _session, name in ordered))
    # A later failure in the same move needs its own repeat window. The batch ID stays out of the key:
    # each automatic retry in refusal_watch._complete_groups makes a new batch.
    identities = sorted(batch.native_sessions.get(session, batch.failed_before_claim.get(session, session)) for session in pending)
    members = sha256("\0".join((*identities, *sorted(causes))).encode()).hexdigest()
    if move_faults.send(fault, f"account-move:{group}:{batch.target}:{members}"):
        batch.alerted.update(pending)


def _group_excludes_test_members(intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget, *, retry: bool) -> bool:
    return not retry and (isinstance(intent, moves.FollowGroupAccount) or intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT)


def move_sessions(sessions: list[str], target: str, *, why: str, warn_seconds: int = 0,
                  requester: str = "", cause: moves.MoveCause = "by hand",
                  source_accounts: Mapping[str, str] = _NO_SOURCE_ACCOUNTS,
                  request: DetachedMoveRequest | NewMoveRequest | moves.PendingMoveRequest = _NEW_MOVE_REQUEST,
                  intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget =
                  moves.ExplicitMoveTarget.REQUESTED_ACCOUNT,
                  staff_members: Collection[staff.StaffId] = (), user_command: bool = False,
                  refused_members: Mapping[str, str] = _NO_SOURCE_ACCOUNTS,
                  initiator: moves.MoveInitiator = moves.MoveInitiator.HAND,
                  operation: str = "", restart: bool = False) -> list[MoveResult]:
    """Move the selected sessions now.

    A user command has priority. Automatic moves keep busy rows in the batch.
    A newer user command waits for an older user command.
    The source_accounts map contains process evidence. A retry reads its saved source from the request.
    With restart, a live session on the target account stops and resumes too.
    """
    preparation = moves.current_move_preparation.get() or moves.MovePreparation(time.monotonic())
    if isinstance(request, DetachedScheduledMove):
        preparation = moves.MovePreparation(request.triggered_at)
    selected = list(dict.fromkeys(sessions))
    if not selected:
        return []
    members: dict[str, ResolvedMoveMember] = {}
    retry_command = user_command and why == _MOVE_RETRY_REASON
    # A retry of a saved test move keeps its member's own claim.
    retry_test_member = (len(selected) == 1 and intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT
                         and (retry_command or isinstance(request, moves.PendingMoveRequest)))
    excludes_test = _group_excludes_test_members(intent, retry=retry_test_member)
    batch = MoveBatch(members, intent, request, target, is_retry_command=retry_command,
                      user_command=user_command, initiator=initiator, preparation=preparation, restart=restart,
                      automatic=not user_command and (cause != "by hand" or initiator is moves.MoveInitiator.AUTOMATIC))
    if batch.needs_transferred_claim():
        batch.preparation = None
    if operation:
        batch.request_id = operation
    elif isinstance(request, DetachedMoveRequest):
        batch.request_id = request.request_id
    elif isinstance(intent, moves.SelectedGroupMove) and intent.initial_batch:
        batch.request_id = intent.initial_batch
    record = staff.StaffSnapshot(())
    try:
        record = staff.initial_snapshot()
        fixed_members: Collection[staff.StaffId | str] = staff_members
        if isinstance(request, DetachedMoveRequest):
            fixed_members = frozenset[str]((*staff_members, *request.staff_members))
        if excludes_test:
            selected = [session for session in selected if not _is_test_move_reference(record, session)]
            fixed_members = frozenset(member for member in fixed_members if not _is_test_move_reference(record, member))
            if not selected:
                return []
        entries = {} if all(session in refused_members for session in selected) else pane_record.read_strict(herdr.shared_session())
        batch.launch_entries = entries
        if isinstance(request, DetachedMoveRequest) and user_command != isinstance(request, DetachedHandMoveRequest):
            raise ValueError("a detached hand move requires its original deadline")
        if isinstance(request, DetachedHandMoveRequest):
            batch.deadline = request.deadline
        by_owner: dict[pane_launch.StaffLaunchReference | pane_launch.NativeLaunchReference, str] = {}
        aliases: dict[str, str] = {}
        sources = batch.source_accounts
        for session in selected:
            fixed_member = session in fixed_members
            if isinstance(request, (moves.PendingMoveRequest, DetachedMoveRequest)) and not fixed_member:
                member = _native_move_member(session, entries, owner=record.by_current_session(session))
            else:
                member = (_staff_move_member(staff.StaffId(session), record)
                          if fixed_member else _batch_member(session, record, entries))
            if excludes_test and (member.test_member or _is_test_move_reference(record, member.reference)):
                continue
            primary = by_owner.setdefault(member.owner, session)
            aliases[session] = primary
            _ = members.setdefault(primary, member)
            if session in refused_members:
                batch.results[primary] = StopFailed(session, refused_members[session])
                if refused_members[session] == accounts.SEVERAL_LIVE_PROCESSES:
                    row = member.staff_row(record)
                    batch.failed_before_claim[primary] = str(row.current_session) if row else member.reference
            if label := source_accounts.get(session):
                _ = sources.setdefault(primary, label)
        selected = list(members)
        if not selected:
            return []
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        results: list[MoveResult] = []
        for session in selected:
            if (batch.needs_transferred_claim() and isinstance(request, DetachedMoveRequest)
                    and session not in request.staff_members):
                try:
                    if not _owns_detached_request(session, request.request_id):
                        results.append(moves.MoveSuperseded(session))
                        continue
                except (OSError, ValueError) as read_error:
                    results.append(StopFailed(session, str(read_error)))
                    continue
            results.append(StopFailed(session, str(error)))
        for session in selected:
            member = members[session] = _batch_member(session, record, {})
            row = member.staff_row(record)
            batch.failed_before_claim[session] = str(row.current_session) if row else member.reference
        _begin_move_progress(batch, record, {}, cause, why)
        for session, result in zip(selected, results):
            batch.results[session] = result
            _write_move_progress(batch, session, result)
        _publish_batch_progress(batch, ended=True)
        _try_pending_alert(batch, batch.launch_entries)
        return results
    if batch.preparation is not None and len(batch.results) < len(selected):
        batch.preparation = batch.preparation.admitted()
        batch.admitted_at = batch.preparation.triggered_at + batch.preparation.step_times[moves.MoveStep.TRIGGER_TO_ADMISSION]
    else:
        batch.admitted_at = time.monotonic()
    batch.destinations.update(dict.fromkeys(selected, target))
    token = _move_batch.set(batch)
    try:
        with ExitStack() as scope:
            if isinstance(intent, moves.SelectedGroupMove):
                _ = scope.enter_context(accounts.keep_group_batch_registered(intent.group, batch.request_id))
            try:
                _begin_move_progress(batch, record, entries, cause, why)
            except (OSError, ValueError, RecursionError) as error:
                if not isinstance(batch.origin, DetachedScheduledMove):
                    raise
                return [StopFailed(session, str(error)) for session in aliases]
            for session, refusal in batch.results.items():
                _write_move_progress(batch, session, refusal)
            eligible = [session for session in selected if session not in batch.results]
            try:
                if isinstance(batch.intent, moves.SelectedGroupMove) and isinstance(batch.progress, MoveBatchProgress):
                    accounts.register_group_batch(batch.intent.group, batch.progress.record.progress)
                caller = staff.lead_identity(record=record)
                caller_row = record.by_current_session(caller) if caller else None
                caller_selected = any(member.reference == caller or (caller_row is not None and member.reference == caller_row.id)
                                      for member in members.values())
                may_handoff = _detached_moves.get() or caller_selected
                batch.transfer_held = batch.automatic and may_handoff and isinstance(batch.origin, NewMoveRequest)
                if (eligible and batch.admits_one_at_a_time(cause, warn_seconds)
                        and not caller_selected):
                    results = _run_scheduled_moves(eligible, target, why=why, requester=requester,
                                                   cause=cause, source_accounts=sources, detach=may_handoff, record=record)
                else:
                    results = (_run_moves(eligible, target, why=why, warn_seconds=max(0, warn_seconds),
                                          requester=requester, cause=cause, source_accounts=sources,
                                          settings=conf.read("shutdown"), may_handoff=may_handoff) if eligible else [])
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                results = [batch.results.get(session, StopFailed(session, str(error))) for session in eligible]
            batch.results.update(zip(eligible, results))
            for session, result in batch.results.items():
                if isinstance(result, WorkerNeedsPaneMove):
                    batch.results[session] = _run_pane_move(batch, session, staff.StaffId(result.session_id), why)
            for session in selected:
                _write_move_progress(batch, session, batch.results[session])
            _publish_batch_progress(batch, ended=True)
            return [batch.results[aliases[session]] for session in sessions if session in aliases]
    finally:
        if batch.worker_reads is not None:
            batch.worker_reads.finished = True
            batch.worker_reads = None
        _move_batch.reset(token)
        if entries or batch.native_sessions or batch.failed_before_claim:
            _try_pending_alert(batch, entries)


def _run_pane_move(batch: MoveBatch, session: str, member: StaffId, why: str) -> MoveResult:
    """Finish the move of a worker that paused or exited before the batch locked its row."""
    target = batch.destinations.get(session, batch.target)
    _write_move_progress(batch, session, moves.MemberMoving(datetime.now(timezone.utc), target))
    try:
        outcome = accounts.move_held_worker(member, target, why=why)
    except Exception as error:
        _write_move_progress(batch, session, accounts.raised_worker_move(member, error))
        raise
    if isinstance(outcome, accounts.SessionIdlePaneClosed):
        return WorkerKeptStopped(member, accounts.move_result_line(outcome).partition(": ")[2], NoWorkToStart())
    if isinstance(outcome, accounts.SessionMoveRefused):
        if not outcome.returncode:
            # The worker resumed and has no work, or it is paused or exited and has no conversation to resume.
            return WorkerKeptStopped(member, outcome.reason, NoAccountSaved() if outcome.stopped else NoWorkToStart())
        # The refusal has facts that StopFailed does not keep.
        _write_move_progress(batch, session, outcome)
        return StopFailed(member, outcome.reason)
    return outcome


def _read_move_source(member: ResolvedMoveMember, identity: str, record: StaffSnapshot, *, check_presence: bool
                      ) -> LiveMoveSource | StoppedMoveSource | StopFailed | SessionNotFound:
    owner = member.staff_row(record)
    if owner is None and isinstance(member.owner, pane_launch.StaffLaunchReference):
        return StopFailed(member.reference, "staff member is unavailable")
    if owner is not None and owner.current_session != identity:
        return moves.MoveWaitingForRow(identity, "the move owner changed while holding its row",
                                       moves.RETRY_COMMAND if identity else "")
    try:
        source_panes = _move_pass_panes.get()
        if source_panes is None:
            publication = pane_record.publication_for_session(identity, record=record)
        else:
            known_owner = record.by_current_session(identity)
            references = (known_owner.id, identity) if known_owner is not None else (identity,)
            publication = source_panes.publications.newest(references)
        token = _move_panes.set(source_panes)
        try:
            with ExitStack() as scope:
                if source_panes is not None:
                    _ = scope.enter_context(pane_launch.observed_kind_panes(source_panes))
                    _ = scope.enter_context(herdr.observe_runtime_identities(source_panes.identities))
                    _ = scope.enter_context(herdr.observed_move_panes(source_panes.reads))
                if owner is not None and base_kind(owner.kind) == "producer":
                    configuration = models_registry.launch_snapshot()
                    kind = models_registry.producer_launch_settings(name=owner.name, staff_id=owner.id, kind=owner.kind, configuration=configuration).kind
                    if models_registry.producer_profile_is_bound(owner.name, configuration):
                        observed = _producer_current_kind(owner, publication.entry if publication is not None else None)
                        if isinstance(observed, str):
                            kind = observed
                elif publication is not None:
                    kind = pane_launch.agent_kind(publication.entry, record=record)
                else:
                    kind = "claude"
                    if owner is not None:
                        try:
                            kind = pane_launch.current_kind(owner)
                        except ValueError:
                            pass  # The stop still requires exact native process proof.
                tab = _tab_of(member.reference)
            running = running_on_account(identity, tab.pane_id if isinstance(tab, herdr.TabSession) else "",
                                         kind=kind, capture_generation=True)
        finally:
            _move_panes.reset(token)
        if isinstance(running, ResumeFailed):
            return StopFailed(identity, running.reason)
        if isinstance(running, LiveMoveSource):
            if running.session.account == "unknown account":
                return StopFailed(identity, "live process account is unreadable")
            if (owner is not None and base_kind(owner.kind) == "unit" and kind == "claude"
                    and isinstance(tab, herdr.TabSession) and publication is not None
                    and tab.pane_id == publication.entry["pane_id"] and tab.session_id == identity):
                return replace(running, pane=PreparedMovePane(tab, publication))
            return running
        if check_presence and owner is None:
            target = stop_target(identity, strict=True)
            if isinstance(target, StopFailed):
                return target
            if isinstance(target, SessionNotFound) and publication is None and isinstance(tab, SessionNotFound):
                return target
        return StoppedMoveSource()
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return StopFailed(identity, str(error))


def _retry_pause_move_prompt(pause: staff.Paused, running: ClaudeUp, request: moves.LatestMoveRequest,
                             why: str) -> ClaudeUp | ResumePending:
    if not running.pane_id:
        return ResumePending(running.session_id, running.account, "the pane is unavailable for the pause notice")
    if os.environ.get("HERDR_PANE_ID") == running.pane_id:
        from scripts.agents.restart import SAME_PANE_CONTINUATION_REFUSAL

        return ResumePending(running.session_id, running.account, SAME_PANE_CONTINUATION_REFUSAL)
    move = MoveResume(request.source_account)
    kind = "codex" if running.account.startswith("codex") else "claude"
    message = resume_message(why, pause=pause, backend=kind, move=move.account_notice(running.account))
    result = _submit_pause_move_prompt(herdr.Herdr(herdr.shared_session()),
        replace(running, start_state=ClaudeStartState.STARTED), message)
    if isinstance(result, PauseMovePromptRefused):
        return ResumePending(running.session_id, running.account, result.reason)
    return result


def _retry_live_move(row: LockedMoveRow, running: ClaudeUp, record: StaffSnapshot, request_id: str,
                     why: str) -> ClaudeUp | ResumePending | StopFailed:
    owner = row.member.staff_row(record)
    if owner is None or base_kind(owner.kind) not in ("unit", "showrunner") or not isinstance(owner.paused, staff.Paused):
        return running
    try:
        current = moves.read_latest_request(row.identity)
        if not isinstance(current, moves.LatestMoveRequest) or current.request_id != request_id:
            return moves.MoveSuperseded(row.identity)
        return _retry_pause_move_prompt(owner.paused, running, current, why)
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        return StopFailed(row.identity, str(error))


def _prepare_move(row: LockedMoveRow, account: str, record: StaffSnapshot, *, check_presence: bool
                  ) -> MoveStopTarget | ClaudeUp | StopFailed | SessionNotFound:
    began = monotonic()
    source = _read_move_source(row.member, row.identity, record, check_presence=check_presence)
    batch = _move_batch.get(None)
    if batch is not None:
        batch.record_member_step(row.session, moves.MoveStep.SOURCE_READ, began)
    if isinstance(source, (StopFailed, SessionNotFound)):
        return source
    try:
        if isinstance(source, LiveMoveSource) and source.session.account == account and not (batch is not None and batch.restart):
            if (owner := row.member.staff_row(record)) is not None:
                kind = "codex" if account.startswith("codex") else "claude"
                member_account.repair_home(owner, kind, source.pid)
            return source.session
        if row.marked_target != account and not row.took_group_claim:
            _ = row.lock.enter_context(staff.mark_row_move(row.member.row_key, account))
            row.marked_target = account
        return MoveStopTarget(row.member, row.identity, source)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure) as error:
        return StopFailed(row.identity, str(error))


def _warn_moves(plans: Mapping[str, MoveStopTarget], target: str, why: str, seconds: int) -> None:
    warning_until = monotonic() + seconds
    with ThreadPoolExecutor(max_workers=len(plans)) as pool:
        warnings = [pool.submit(_warn_session, plan.member.reference, target, why, seconds) for plan in plans.values()]
        for warning in warnings:
            try:
                warning.result()
            except Exception:
                pass  # A failed warning does not prevent the requested stop.
    _ = Event().wait(max(0.0, warning_until - monotonic()))


def _remove_latest_move(identity: str, request_id: str) -> None:
    try:
        moves.remove_latest_request(identity, request_id)
    except (OSError, ValueError) as error:
        print(f"shutdown: could not remove the latest move request: {error}", file=sys.stderr)


def _claim_move_request(row: LockedMoveRow, batch: MoveBatch, target: str, *, new: bool) -> bool:
    claim = _move_claim(batch, target)
    try:
        with _group_claim_lock(batch):
            current = moves.read_latest_request(row.identity)
            retry = batch.origin
            if batch.preserves_saved_request() and isinstance(retry, moves.PendingMoveRequest):
                if (isinstance(current, moves.LatestMoveRequest) and current == retry.request
                        and current.generation == retry.request.generation):
                    return True
                batch.results[row.session] = moves.MoveSuperseded(row.identity)
                row.lock.close()
                return False
            if not new:
                superseded = (current != claim or
                              (not batch.user_command and moves.hand_move_ahead(row.identity, batch.request_id) is not None))
            elif row.identity in batch.claimed:
                superseded = not _is_request(current, batch.request_id)
            elif not batch.user_command:
                # An automatic move never takes a row from a live user command.
                superseded = (isinstance(current, moves.LatestMoveRequest) and moves.claim_is_live(current)
                              or moves.hand_move_ahead(row.identity, batch.request_id) is not None)
            else:
                superseded = _saved_retry_was_replaced(batch, row.identity, current)
            if new and not superseded:
                superseded = _newer_mac_request(batch, row.identity, current)
            if new and not superseded:
                name = (retry.member.name if isinstance(retry, moves.PendingMoveRequest)
                        and isinstance(row.member.owner, pane_launch.NativeLaunchReference) else row.member.name)
                moves.write_latest_request(row.identity, _claim_with_saved_source(batch, row.identity, claim, current),
                                           name=name)
        if superseded:
            batch.results[row.session] = moves.MoveSuperseded(row.identity)
            row.lock.close()
            return False
        if batch.user_command:
            batch.claimed.add(row.identity)
    except moves.GroupAdmissionClosed:
        _remove_latest_move(row.identity, batch.request_id)
        batch.results[row.session] = moves.MoveStoppedByUser(row.identity)
        row.lock.close()
        return False
    except (OSError, ValueError) as error:
        batch.results[row.session] = StopFailed(row.identity, f"cannot record or read the latest move request: {error}")
        row.lock.close()
        return False
    return True


def _run_moves(selected: list[str], target: str, *, why: str, warn_seconds: int, requester: str,
               cause: moves.MoveCause, source_accounts: Mapping[str, str], settings: conf.ConfigRead,
               may_handoff: bool) -> list[MoveResult]:
    """Move the free rows at once, then wait for the held rows and move them in later passes."""
    batch = _move_batch.get()
    aliases: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=1) as pool:
        watch = MoveHolderWatch(batch, settings, pool, local=not may_handoff)
        held = watch.held
        move_pass = partial(_run_move_pass, watch=watch, aliases=aliases, target=target, why=why,
                            warn_seconds=warn_seconds, requester=requester, cause=cause, source_accounts=source_accounts)
        try:
            handed_off = move_pass(selected)
            while not handed_off and held and _await_row_operation(batch.deadline):
                handed_off = move_pass(list(held))
            if not handed_off and watch.future is not None and not _group_stop_requested(batch):
                _retry_hung_rows(watch, move_pass, settings)
        finally:
            watch.cancel()
            _end_user_claims(held)
    _finish_held_rows(watch)
    _report_recovered_rows(batch)
    return [batch.results[aliases.get(session, session)] for session in selected]


def _finish_held_rows(watch: MoveHolderWatch) -> None:
    batch = watch.batch
    for session, row in watch.held.items():
        if session not in batch.results:
            reason = f"another operation holds this row ({row.holder})" if row.holder else row.reason
            command = _move_lock_command(batch, row.identity, batch.target)
            batch.results[session] = moves.MoveWaitingForRow(session, reason, command)


def _group_stop_requested(batch: MoveBatch) -> bool:
    if not isinstance(batch.intent, moves.SelectedGroupMove):
        return False
    return accounts.group_batch_stop_requested(batch.intent.group, batch.request_id, batch.intent.selection_id)


def _hung_row_holder(row: RowHeld) -> lock_holder.ProvedLockHolder | None:
    """Prove the current slot owner before checking the restart claim."""
    if isinstance(row.blocker, (QueueClaim, UnprovedRowHolder)):
        return None
    try:
        keys = dict.fromkeys((moves.native_row_key(row.identity), row.member.row_key,
                              *((row.blocker.key,) if isinstance(row.blocker, SlotLockHolder) else ())))
        for key in keys:
            if isinstance(staff.row_activity(key), staff.RowAvailable):
                continue
            proof = staff.prove_slot_holder(key)
            if proof is not None and (not proof.record.restart or shutdown_record.has_holder_record(proof.record)):
                return proof
            return None
        if isinstance(row.member.owner, pane_launch.StaffLaunchReference) and _restart_holds(row.member.row_key):
            return shutdown_record.prove_restart_holder(row.member.row_key)
    except (OSError, ValueError):
        pass
    return None


def _holder_operation(command: str) -> str:
    try:
        for argument in shlex.split(command):
            if argument in ("restart", "resume", "move", "stop", "start"):
                return argument
            if argument == "batch":
                return "move"
    except ValueError:
        pass
    return "task"


@dataclass(frozen=True)
class HolderRecovery:
    row: RowHeld
    holder: lock_holder.HolderRecord
    outcome: lock_holder.HolderEnd
    stuck_seconds: float


def _report_holder_recovery(recovery: HolderRecovery, account: str, remainder: str = "") -> None:
    row, holder = recovery.row, recovery.holder
    name = row.member.name or row.session
    operation = "restart" if holder.restart else _holder_operation(holder.command)
    print(f"{name}: ended a hung {operation} (pid {holder.pid}) after {recovery.stuck_seconds:g} s "
          + f"and moved it to {account}{remainder}")


def _complete_recovered_restart(locked: LockedMoveRow, result: ClaudeUp, batch: MoveBatch) -> None:
    recovery = batch.recoveries.get(locked.session)
    if (recovery is None or not recovery.holder.restart or recovery.outcome is not lock_holder.HolderEnd.ENDED
            or recovery.row.member.row_key != locked.member.row_key or recovery.row.identity != locked.identity):
        return
    row = locked.member
    name = row.name or locked.session
    path = shutdown_record.record_path()
    remainder = ""
    try:
        shutdown_record.forget_moved(row.row_key)
    except (OSError, ValueError) as error:
        print(f"{name}: could not remove the row from {path}: {error}", file=sys.stderr)
    else:
        try:
            left = len(shutdown_record.read())
        except (OSError, ValueError) as error:
            print(f"{name}: could not read {path}: {error}", file=sys.stderr)
        else:
            remainder = (f". Restart left {left} rows. Run ~/.claude/scripts/lib/py "
                         + "~/.claude/scripts/agents/shutdown.py restart to finish them")
    _report_holder_recovery(recovery, result.account, remainder)


class NoProvedHolder:
    """The deadline check found no holder that it could signal."""


@final
class MoveHolderWatch:
    """Track rows that a move still waits for."""

    def __init__(self, batch: MoveBatch, settings: conf.ConfigRead, pool: ThreadPoolExecutor, *, local: bool) -> None:
        self.batch = batch
        self.settings = settings
        self.account_config = conf.read("accounts")
        self.pool = pool
        self.local = local
        self.held: dict[str, RowHeld] = {}
        self.future: Future[None] | None = None
        self.recoveries: dict[str, Future[HolderRecovery | NoProvedHolder]] = {}
        self.wake = Event()
        self.lock = Lock()
        self.checked: set[str] = set()
        self.signaled: set[str] = set()
        self.cancelled = False

    def set_deadline(self) -> None:
        if self.batch.deadline == math.inf:
            self.batch.deadline = monotonic() + self.account_config.number("move.stuck_seconds")

    def record(self, session: str, row: RowHeld) -> None:
        self.set_deadline()
        with self.lock:
            self.held[session] = row
            if session not in self.recoveries:
                self.recoveries[session] = Future()
        if self.local:
            self.watch_locally()

    def watch_locally(self) -> None:
        self.local = True
        if self.held and self.future is None:
            self.future = self.pool.submit(self.at_deadline, self.batch.deadline)

    def take(self, session: str) -> None:
        with self.lock:
            _ = self.held.pop(session, None)
            recovery = self.recoveries.get(session) if session in self.signaled else None
        if recovery is not None:
            outcome = recovery.result()
            if isinstance(outcome, HolderRecovery):
                self.batch.recoveries[session] = outcome

    def cancel(self) -> None:
        with self.lock:
            self.cancelled = True
        self.wake.set()

    def at_deadline(self, deadline: float) -> None:
        _ = self.wake.wait(max(0.0, deadline - monotonic()))
        if monotonic() >= deadline:
            self.check_holders()

    def ready_rows(self) -> Generator[tuple[str, HolderRecovery | NoProvedHolder]]:
        self.wake.set()
        checks = {self.recoveries[session]: session for session in self.held}
        if checks:
            # The first check can miss rows that enter the watch after the deadline.
            _ = self.pool.submit(self.check_holders)
        for check in as_completed(checks):
            yield checks[check], check.result()

    def check_holders(self) -> None:
        with self.lock:
            if self.cancelled:
                return
            rows = tuple(row for session, row in self.held.items() if session not in self.checked)
            self.checked.update(row.session for row in rows)
            checks = {row.session: self.recoveries[row.session] for row in rows}
        proved: dict[lock_holder.ProvedLockHolder, list[RowHeld]] = {}
        protected: set[lock_holder.HolderRecord] = set()

        def still_waiting(row: RowHeld) -> bool:
            current = self.held.get(row.session)
            return (current is not None and current.identity == row.identity
                    and current.member.row_key == row.member.row_key
                    and isinstance(current.blocker, (SlotLockHolder, RestartRowHolder)))

        def send_if_waiting(proof: lock_holder.ProvedLockHolder, send: Callable[[], None]) -> bool:
            with self.lock:
                if self.cancelled or not any(still_waiting(row) for row in proved[proof]):
                    return False
                intent = self.batch.intent
                try:
                    with accounts.group_member_admission(intent, self.batch.request_id) if isinstance(
                            intent, moves.SelectedGroupMove) else nullcontext():
                        holder = proof.record
                        if self.batch.user_command:
                            send()
                        elif not moves.signal_stalled_holder(moves.ClaimOwner(holder.pid, holder.start), stuck_seconds, send):
                            protected.add(holder)
                            return False
                except (moves.GroupAdmissionClosed, OSError, subprocess.SubprocessError):
                    return False
                self.signaled.update(row.session for other, matched in proved.items() if other.record == proof.record
                                     for row in matched if still_waiting(row))
                return True

        try:
            for row in rows:
                proof = _hung_row_holder(row)
                if proof is None:
                    checks[row.session].set_result(NoProvedHolder())
                else:
                    proved.setdefault(proof, []).append(row)
            if proved:
                stuck_seconds = self.account_config.number("move.stuck_seconds")

                ended: set[moves.ClaimOwner] = set()

                def publish(proof: lock_holder.ProvedLockHolder, outcome: lock_holder.HolderEnd) -> None:
                    if outcome is lock_holder.HolderEnd.ENDED:
                        holder = proof.record
                        ended.add(moves.ClaimOwner(holder.pid, holder.start))
                        operation = "restart" if holder.restart else _holder_operation(holder.command)
                        names = ", ".join(row.member.name or row.session for row in proved[proof])
                        limit_stops.record(limit_stops.ConfigLimit("accounts", "move.stuck_seconds"), stuck_seconds,
                                           f"account move ended a hung {operation} (pid {holder.pid}) that held {names}")
                    for row in proved[proof]:
                        if proof.record in protected:
                            checks[row.session].set_result(NoProvedHolder())
                        else:
                            checks[row.session].set_result(HolderRecovery(row, proof.record, outcome, stuck_seconds))

                proofs = {proof: partial(_hung_row_holder, matched[0]) for proof, matched in proved.items()}
                lock_holder.end_all(proofs, float(self.settings.text("kill_grace_seconds")),
                                    send_if_waiting=send_if_waiting, publish=publish)
                for owner in ended:
                    moves.record_ended_moves(owner, _deliver_move_prompt)
        except BaseException as error:
            for check in checks.values():
                if not check.done():
                    check.set_exception(error)
            raise


def _retry_hung_rows(watch: MoveHolderWatch, move_pass: Callable[[list[str]], bool],
                     settings: conf.ConfigRead) -> None:
    """Retry pending rows after the holder check."""
    batch = _move_batch.get()
    held = watch.held
    for session, recovery in watch.ready_rows():
        if isinstance(recovery, NoProvedHolder):
            if move_pass([session]):
                return
            continue
        batch.recoveries[session] = recovery
        watch.record(session, replace(held[session], holder=recovery.holder.description))
        if recovery.outcome is lock_holder.HolderEnd.UNCONFIRMED:
            continue
        deadline = monotonic() + settings.number("upkeep_row_wait_seconds")
        while True:
            if move_pass([session]):
                return
            if session not in held:
                break
            watch.record(session, replace(held[session], holder=recovery.holder.description))
            if not _await_row_operation(deadline):
                break


def _report_recovered_rows(batch: MoveBatch) -> None:
    for session, recovery in batch.recoveries.items():
        row, holder = recovery.row, recovery.holder
        result = batch.results.get(session)
        if isinstance(result, ClaudeUp) and recovery.outcome is lock_holder.HolderEnd.ENDED and not holder.restart:
            _report_holder_recovery(recovery, result.account)
        elif isinstance(result, (StopFailed, ResumePending)):
            command = _move_lock_command(batch, row.identity, batch.target)
            detail = f"{result.reason} ({holder.description})"
            if isinstance(result, moves.MoveWaitingForRow):
                batch.results[session] = replace(result, reason=detail, command=command)
            else:
                batch.results[session] = replace(result, reason=f"{detail}.{_move_retry_advice(command)}")


def _finish_group_move_on_target(row: LockedMoveRow, batch: MoveBatch, account: str) -> bool:
    member = staff.StaffId(row.member.reference)
    admission = moves.read_member_move_claims(member).admitted
    if (isinstance(admission, moves.MemberMoveClaim) and isinstance(admission.request.driver, moves.NativeGroupMove)
            and admission.request.account == account and (admission.request.operation == batch.request_id
                or batch.intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT)):
        if admission.authority_generation:
            row.lock.close()
            try:
                with accounts.worker_moves_remote_checks():
                    if not moves.finish_authority_member_move(member, admission.request.operation,
                                                               admission.authority_generation):
                        return False
            except (OSError, ValueError, subprocess.SubprocessError):
                return False
        return moves.finish_member_move(member, admission)
    return True


def _claim_locked_row(row: LockedMoveRow, batch: MoveBatch, target: str, admitted: dict[str, LockedMoveRow], *,
                      new: bool) -> bool:
    admitted[row.member.row_key] = row
    admitted[moves.native_row_key(row.identity)] = row
    began = monotonic()
    claimed = _claim_move_request(row, batch, target, new=new)
    batch.record_member_step(row.session, moves.MoveStep.CLAIM, began)
    return claimed


def _prepare_locked_row(row: LockedMoveRow, batch: MoveBatch, target: str, record: StaffSnapshot, *,
                        check_presence: bool, why: str) -> MoveStopTarget | MoveResult:
    batch.destinations[row.session] = target
    member = row.member.staff_row(record)
    if member is not None and staff.must_stay_stopped(member):
        # The pane move takes the row lock itself, so it runs after this pass.
        _remove_latest_move(row.identity, batch.request_id)
        return WorkerNeedsPaneMove(member.id)
    plan = _prepare_move(row, target, record, check_presence=check_presence)
    if isinstance(plan, MoveStopTarget):
        if isinstance(plan.source, LiveMoveSource):
            batch.source_accounts[row.session] = plan.source.session.account
        return plan
    if isinstance(plan, ClaudeUp):
        if batch.is_retry(row.identity):
            plan = _retry_live_move(row, plan, record, batch.request_id, why)
        if isinstance(plan, ClaudeUp):
            if row.member.staff_row(record) is not None and not _finish_group_move_on_target(row, batch, plan.account):
                plan = ResumePending(row.identity, plan.account, "move completion unconfirmed")
            else:
                _complete_recovered_restart(row, plan, batch)
    if isinstance(plan, (ClaudeUp, SessionNotFound)):
        _remove_latest_move(row.identity, batch.request_id)
    return plan


def _run_scheduled_moves(selected: list[str], target: str, *, why: str, requester: str,
                         cause: moves.MoveCause, source_accounts: Mapping[str, str], detach: bool,
                         record: StaffSnapshot) -> list[MoveResult]:
    batch = _move_batch.get()
    if detach:
        assert batch.preparation is not None
        for session in selected:
            batch.native_sessions[session] = batch.members[session].reference
        staff_args = tuple(batch.members[session].reference for session in selected
                           if isinstance(batch.members[session].owner, pane_launch.StaffLaunchReference))
        _handoff_batch(selected, target, why, 0, cause, source_accounts,
                       scheduled=batch.preparation, staff_members=staff_args)
        return [MoveHandedOff(batch.native_sessions[session]) for session in selected]

    with ExitStack() as access, herdr.process_action():
        locks: dict[str, LockedMoveRow] = {}
        admitted: dict[str, LockedMoveRow] = {}
        source_panes = MoveSourcePanes(record)
        waited: set[str] = set()

        def prepare(session: str) -> MoveStopTarget | RowHeld | MoveResult:
            began = monotonic()
            row = _lock_move_row(session, target, access, admitted, user_command=False)
            batch.record_member_step(session, moves.MoveStep.ROW_LOCK, began)
            if isinstance(row, RowHeld):
                waited.add(session)
            if not isinstance(row, LockedMoveRow):
                return row
            if row.session != session or row.member.test_member:
                row.lock.close()
                return moves.MoveSuperseded(row.identity)
            locks[session] = row
            if not _claim_locked_row(row, batch, target, admitted, new=True):
                return batch.results[session]
            current = staff.initial_snapshot() if isinstance(row.member.owner, pane_launch.StaffLaunchReference) else record
            panes = source_panes if session not in waited and current.rows == record.rows else MoveSourcePanes(current)
            token = _move_pass_panes.set(panes)
            try:
                plan = _prepare_locked_row(row, batch, target, current, check_presence=False, why=why)
            finally:
                _move_pass_panes.reset(token)
            if isinstance(plan, MoveStopTarget):
                began = monotonic()
                claimed = _claim_move_request(row, batch, target, new=False)
                batch.record_member_step(session, moves.MoveStep.CLAIM_RECHECK, began)
                if not claimed:
                    return batch.results[session]
            else:
                row.lock.close()
            return plan

        return _move_now(selected, target, why=why, requester=requester, cause=cause,
                         source_accounts=source_accounts, plans={}, locks=locks, admitted_record=record,
                         renewals=access, prepare=prepare)


def _run_move_pass(sessions: list[str], *, watch: MoveHolderWatch, aliases: dict[str, str], target: str, why: str,
                   warn_seconds: int, requester: str, cause: moves.MoveCause, source_accounts: Mapping[str, str]) -> bool:
    """Move the free rows and keep the held rows for a later pass."""
    batch = _move_batch.get()
    results = batch.results
    held = watch.held
    locks: dict[str, LockedMoveRow] = {}
    admitted: dict[str, LockedMoveRow] = {}
    warned: set[str] = set()
    check_presence = isinstance(batch.origin, moves.PendingMoveRequest)

    def handoff(chosen: Mapping[str, str], account: str) -> None:
        watch.cancel()
        if batch.user_command:
            watch.set_deadline()
        _hand_over(_handoff_locked_moves(chosen, locks, account, why, warn_seconds, cause, source_accounts), held)

    with ExitStack() as cleanup:
        stop_requested = bool(held) and _group_stop_requested(batch)
        for session in sessions:
            if stop_requested:
                identity = batch.native_sessions.get(session, session)
                _remove_latest_move(identity, batch.request_id)
                _ = held.pop(session, None)
                results[session] = moves.MoveStoppedByUser(identity)
                _write_move_progress(batch, session, results[session])
                continue
            began = monotonic()
            row = _lock_move_row(session, target, cleanup, admitted, user_command=batch.user_command)
            if isinstance(row, RowHeld):
                _show_row_wait(batch, row, target)
                watch.record(session, row)
                continue
            batch.record_member_step(session, moves.MoveStep.ROW_LOCK, began)
            watch.take(session)
            if not isinstance(row, LockedMoveRow):
                results[session] = row
                _write_move_progress(batch, session, row)
                continue
            if row.session != session:
                aliases[session] = row.session
                continue
            if not _claim_locked_row(row, batch, target, admitted, new=not isinstance(batch.origin, DetachedMoveRequest)):
                _write_move_progress(batch, session, results[session])
                continue
            locks[session] = row
        caller = staff.lead_identity()
        force_child = _detached_moves.get()
        if (batch.user_command or batch.transfer_held) and held and (
                force_child or caller and any(row.identity == caller for row in (*locks.values(), *held.values()))):
            chosen = {session: row.identity for session, row in locks.items()}
            chosen.update((session, row.identity) for session, row in held.items())
            handoff(chosen, target)
            return True
        if not force_child:
            watch.watch_locally()
        while locks:
            with herdr.process_action():
                account = (accounts.current_move_account(batch.intent.group)
                           if type(batch.intent) is moves.FollowGroupAccount else target)
                batch.target = account
                record = staff.initial_snapshot()
                ready: dict[str, MoveStopTarget] = {}
                test_sessions: set[str] = set()
                with _move_source_pass(record):
                    for session, row in tuple(locks.items()):
                        prepared = _prepare_locked_row(row, batch, account, record, check_presence=check_presence, why=why)
                        if isinstance(prepared, MoveStopTarget):
                            ready[session] = prepared
                            if row.member.test_member:
                                test_sessions.add(session)
                        else:
                            results[session] = prepared
                            _write_move_progress(batch, session, prepared)
                            row.lock.close()
                if any(plan.identity == caller for plan in ready.values()) or (force_child and ready):
                    if not force_child:
                        _record_launches([plan.member.reference for plan in ready.values()])
                    chosen = {session: session if force_child else plan.identity for session, plan in ready.items()}
                    handoff(chosen, account)
                    return True
                if force_child:
                    break
                if ready:
                    unwarned = {session: plan for session, plan in ready.items() if session not in warned}
                    if warn_seconds and unwarned:
                        _warn_moves(unwarned, account, why, warn_seconds)
                        warned.update(unwarned)
                        locks = {session: locks[session] for session in ready}
                        continue
                    for session in tuple(ready):
                        if not _claim_move_request(locks[session], batch, target, new=False):
                            del ready[session]
                            test_sessions.discard(session)
                            _write_move_progress(batch, session, results[session])
                    if ready:
                        groups = (ready,)
                        if (0 < len(test_sessions) < len(ready)
                                and batch.intent is moves.ExplicitMoveTarget.REQUESTED_ACCOUNT):
                            groups = ({session: plan for session, plan in ready.items() if session not in test_sessions},
                                      {session: plan for session, plan in ready.items() if session in test_sessions})
                        for group in groups:
                            for session in group:
                                _write_move_progress(batch, session, moves.MemberMoving(datetime.now(timezone.utc), account))
                            with ExitStack() as renewals:
                                moved = _move_now(list(group), account, why=why, requester=requester,
                                                  cause=cause, source_accounts=source_accounts, plans=group, locks=locks,
                                                  admitted_record=record, renewals=renewals)
                            results.update(zip(group, moved))
                            for session, result in zip(group, moved):
                                _write_move_progress(batch, session, result)
            break
    for session in sessions:
        identity = batch.native_sessions.get(session, session)
        if session not in held and identity in batch.queued:
            _leave_hand_queue(batch, identity)
    return False


def _hand_over(handed: Mapping[str, MoveResult], held: dict[str, RowHeld]) -> None:
    """Record the handoff results; the child owns the claims and the held rows that it took."""
    batch = _move_batch.get()
    batch.results.update(handed)
    for session, result in handed.items():
        if isinstance(result, MoveHandedOff):
            _ = held.pop(session, None)
            identity = batch.native_sessions[session]
            batch.claimed.discard(identity)
            batch.queued.discard(identity)


def _stop_move(attempt: MoveStopAttempt, deadline: float) -> StopResult:
    token = _move_stop_target.set(attempt)
    try:
        with operation_deadline.within(deadline):
            return _stop(attempt.target.member.reference)
    finally:
        if isinstance(attempt.scheduled, ScheduledStop):
            attempt.scheduled.signal_or_exit.set()
        _move_stop_target.reset(token)
        owner = attempt.target.member.owner
        if attempt.worker_reads is not None and isinstance(owner, pane_launch.StaffLaunchReference):
            attempt.worker_reads.stopped.add(owner.id)


def _relock_move_row(row: LockedMoveRow, target: str) -> None:
    if row.took_group_claim:
        _ = row.lock.enter_context(staff.slot_operation(
            moves.native_row_key("hand:" + row.identity), row.member.name, join=False))
    else:
        _ = row.lock.enter_context(staff.session_operation(row.identity, native_key=moves.native_row_key(row.identity)))
        _ = row.lock.enter_context(staff.mark_row_move(row.member.row_key, target))


def _group_admission_preflight(batch: MoveBatch, plans: Mapping[str, MoveStopTarget],
                               locks: Mapping[str, LockedMoveRow], target: str, record: StaffSnapshot
                               ) -> tuple[dict[str, moves.GroupAdmissionFence], dict[str, StopFailed], set[str]]:
    intent = batch.intent
    workers_pool = intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT and target.startswith("codex")
    fences: dict[str, moves.GroupAdmissionFence] = {}
    failures: dict[str, StopFailed] = {}
    checked: set[str] = set()
    recovering = batch.preserves_saved_request()
    if not plans:
        return fences, failures, checked
    account = note_file.parse_account_label(target)
    if isinstance(account, note_file.NumberedAccountLabel) and any(plan.member.test_member for plan in plans.values()):
        try:
            with accounts.worker_moves_remote_checks():
                _ = moves.test_member_account("workers" if account.tool == "codex" else "units", requested=target)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.update((session, StopFailed(plan.identity, str(error)))
                            for session, plan in plans.items() if plan.member.test_member)
            plans = {session: plan for session, plan in plans.items() if session not in failures}
    remote = not role_map.is_role_map_host()
    revision = intent.selection_id if isinstance(intent, moves.SelectedGroupMove) else ""
    for session, plan in plans.items():
        try:
            fences[session] = moves.read_group_admission_fence(batch.request_id, plan.member.reference, plan.identity, revision)
        except (OSError, ValueError) as error:
            failures[session] = StopFailed(plan.identity, str(error))
    if (recovering and not remote) or not (remote or workers_pool):
        return fences, failures, checked
    released = tuple(plans if remote else fences)
    if remote:
        for session in released:
            locks[session].lock.close()
    for session, fence in tuple(fences.items()):
        try:
            if not remote:
                locks[session].lock.close()
            with accounts.worker_moves_remote_checks():
                owner = plans[session].member.staff_row(record)
                assert owner is not None
                group: role_map.Role = (intent.group if isinstance(intent, moves.FollowGroupAccount) else
                                        "workers" if target.startswith("codex") else moves.member_group(owner))
                test_member = is_test_kind(owner.kind)
                if recovering:
                    local = moves.native_group_claim(owner.id, fence.identity)
                    if (intent is moves.ExplicitMoveTarget.REQUESTED_ACCOUNT and isinstance(local, moves.MemberMoveClaim)
                            and local.authority_generation):
                        selection = moves.member_move_revision(group, member=owner.id, target=target, test_member=test_member)
                        fences[session] = replace(fence, revision=selection, authority_generation=local.authority_generation)
                    else:
                        claim = moves.read_authority_group_claim(owner.id, fence.operation)
                        if claim is not None and claim.admission.identity == fence.identity and claim.admission.target == target:
                            fences[session] = replace(fence, revision=claim.revision, authority_generation=claim.generation)
                elif isinstance(intent, moves.SelectedGroupMove):
                    accounts.check_remote_group_admission(intent, batch.request_id)
                    checked.add(session)
                else:
                    requested = "" if workers_pool and not test_member else target
                    selection = moves.member_move_revision(group, member=fence.reference, target=requested, test_member=test_member)
                    fences[session] = replace(fence, revision=selection)
                if remote and not recovering:
                    current = fences[session]
                    member = staff.StaffId(current.reference)
                    selection = (moves.member_move_revision(group, member=member, target=target, test_member=test_member)
                                 if isinstance(intent, moves.SelectedGroupMove) else current.revision)
                    request = moves.MemberMoveRequest(current.operation, selection, target,
                                                      moves.NativeGroupMove(current.reference, current.identity))
                    try:
                        generation = moves.admit_authority_member_move(
                            member, moves.AccountSelectionAdmission(group, test_member=test_member),
                            request, batch.source_accounts.get(session, ""))
                    except role_map.RemoteCommandRefused as error:
                        if not moves.development_pin_command_unsupported(error):
                            raise
                    else:
                        if not generation:
                            raise moves.GroupAdmissionClosed("The group move no longer owns this request.")
                        fences[session] = replace(current, authority_generation=generation)
        except role_map.RemoteCommandRefused as error:
            if plans[session].member.test_member or not moves.development_pin_command_unsupported(error):
                failures[session] = StopFailed(fence.identity, str(error))
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures[session] = (moves.MoveStoppedByUser(fence.identity) if str(error) == moves.USER_STOP_REASON
                                 else StopFailed(fence.identity, str(error)))
    for session in released:
        if session in failures:
            continue
        row = locks[session]
        try:
            _relock_move_row(row, target)
            if session in fences:
                moves.check_group_admission_fence(fences[session])
        except (OSError, ValueError, staff.StaffRefused) as error:
            row.lock.close()
            failures[session] = StopFailed(row.identity, str(error))
    return fences, failures, checked


def _trust_move_folders(batch: MoveBatch, record: StaffSnapshot, home: Path) -> dict[str, str]:
    """Prepare all folders before the first Claude process can save its own account file."""
    from scripts.production import session_staff
    from scripts.worktree import worktrees

    if home in batch.trust_failures:
        return batch.trust_failures[home]
    resolver = session_staff.RowResolver(record)
    folders: dict[Path, list[str]] = {}
    for session, member in batch.members.items():
        if session in batch.results:
            continue
        row = member.staff_row(record) or record.by_current_session(member.reference)
        try:
            if row is not None:
                _, folder = shutdown_record.launch_folder(row, record, resolver=resolver)
            else:
                entry = max((item for item in batch.launch_entries.values()
                             if pane_launch.reference_id(item) == member.reference),
                            key=lambda item: item["written_at"], default=None)
                if entry is None:
                    continue
                folder = Path(pane_launch.current_launch(entry, record)["cwd"])
        except ValueError:
            # The normal resume path reports a missing launch folder.
            continue
        folders.setdefault(worktrees.moved_launch_folder(folder), []).append(session)
    failures: dict[str, str] = {}
    for folder, members in folders.items():
        try:
            herdr.trust_claude_launch(folder, home)
        except herdr_types.HerdrFailure as error:
            failures.update(dict.fromkeys(members, str(error)))
    batch.trust_failures[home] = failures
    return failures


def _move_now(selected: list[str], target: str, *, why: str, requester: str,
              cause: moves.MoveCause, source_accounts: Mapping[str, str], plans: Mapping[str, MoveStopTarget],
              locks: Mapping[str, LockedMoveRow], admitted_record: StaffSnapshot, renewals: ExitStack,
              prepare: Callable[[str], MoveStopTarget | RowHeld | MoveResult] | None = None) -> list[MoveResult]:
    """Stop and resume each selected row independently."""
    from scripts.herdr import worker_panes
    from scripts.production import worker

    began = monotonic()
    batch = _move_batch.get()

    reads = batch.worker_reads or worker.MoveWorkerReads()

    def start_reads() -> None:
        if batch.worker_reads is not None:
            return
        batch.worker_reads = reads
        parents = (unit.id for member in batch.members.values()
                   if (unit := member.staff_row(admitted_record)) is not None
                   and base_kind(unit.kind) == "unit" and not isinstance(unit.paused, staff.Paused))
        try:
            Thread(target=reads.prepare, args=(parents, admitted_record), daemon=True).start()
        except RuntimeError as error:
            print(f"anomaly: early worker read: {error}", file=sys.stderr)

    trust_failures: dict[str, str] = {}
    label = note_file.parse_account_label(target)
    if not isinstance(label, note_file.NumberedAccountLabel) or label.tool == "claude":
        checked = accounts.check_move_target(target, datetime.now(timezone.utc))
        if isinstance(checked, accounts.MoveRefused):
            for row in locks.values():
                row.lock.close()
            return [StopFailed(plans[session].identity if session in plans else session, checked.reason) for session in selected]
        trust_failures = _trust_move_folders(batch, admitted_record, checked.destination.dir)
    attempts: dict[str, MoveStopAttempt] = {}
    failures: dict[str, StopFailed] = {}
    worker_policies: dict[StaffId, worker_panes.CheckedRolePolicy] = {}
    move_deadline = worker_lifecycle.effective_deadline()
    settings = None
    if prepare is not None:
        began = monotonic()
        settings = conf.read("shutdown")
        if isinstance(batch.progress, MoveBatchProgress):
            batch.progress.record_step(moves.MoveStep.SHUTDOWN_CONFIG_READ, monotonic() - began)
    submitted: dict[str, Future[None]] = {}
    units: dict[str, DeferredUnitMoveFailure] = {}
    deferred_workers: dict[str, StaffRow] = {}
    client = herdr.Herdr(herdr.shared_session())

    @cache
    def read_unit_owners() -> unit_lookup.LabeledProductions:
        from scripts.production import unit_lookup

        return unit_lookup.every_labeled_session()

    def resume_stopped(identity: str, attempt: MoveStopAttempt,
                       reporting: ReportMoveFailureNow | DeferredUnitMoveFailure, *, defer_workers: bool,
                       policies: Mapping[StaffId, worker_panes.CheckedRolePolicy]
                       ) -> ResumeResult | MoveTargetNotReached | moves.MoveSuperseded:
        with moves.time_step(moves.MoveStep.RESUME_SETUP):
            request = attempt.request
            source = "" if isinstance(request, MoveRequestNotRecorded) else request.notice_source
            row = admitted_record.by_current_session(identity)
            paused = row is not None and base_kind(row.kind) in ("unit", "showrunner") and isinstance(row.paused, staff.Paused)
            move = MoveResume(source if paused or not batch.is_retry(identity) else "", defer_worker_restore=defer_workers)
            move.attempt = attempt
            move.independent_unit = row is not None and row.kind == "unit" and not paused
            token = _move_failure_reporting.set(reporting)
            move_token = _move_resume.set(move)
        try:
            if isinstance(attempt.claim, moves.MemberMoveClaim):
                try:
                    member = staff.StaffId(attempt.target.member.reference)
                    attempt.claim = moves.reserve_group_resume(member, attempt.claim)
                    move.group_claim = attempt.claim
                except moves.GroupAdmissionClosed:
                    return moves.MoveSuperseded(identity)
            with ExitStack() as launch:
                with moves.time_step(moves.MoveStep.RESUME_SETUP):
                    _ = launch.enter_context(worker_panes.use_checked_resume_policies(policies))
                    if row is not None and isinstance(label, note_file.NumberedAccountLabel):
                        role = role_map.member_account_role(moves.member_group(row), label.tool)
                        _ = launch.enter_context(moves.use_move_launch_account(row.id, role, target))
                    try:
                        check_group_resume_owner()
                    except moves.GroupAdmissionClosed:
                        return moves.MoveSuperseded(identity)
                resumed = _resume_move(identity, target, requester, why, began, client, move_deadline)
                try:
                    check_group_resume_owner()
                except moves.GroupAdmissionClosed:
                    return moves.MoveSuperseded(identity)
                return resumed
        finally:
            _move_resume.reset(move_token)
            _move_failure_reporting.reset(token)

    def finish_stop_failure(session: str, result: StopFailed | SessionNotFound) -> None:
        batch.results[session] = result
        if (attempt := attempts.get(session)) is not None and not isinstance(attempt.request, MoveRequestNotRecorded):
            _record_move_outcome(attempt.request.journal, result)
        if isinstance(result, moves.MoveStoppedByUser):
            _remove_latest_move(locks[session].identity, batch.request_id)
        _write_move_progress(batch, session, result)
        locks[session].lock.close()

    def run_member(session: str, attempt: MoveStopAttempt,
                   reporting: ReportMoveFailureNow | DeferredUnitMoveFailure, defer_workers: bool,
                   policies: Mapping[StaffId, worker_panes.CheckedRolePolicy]) -> None:
        attempt.step_times[moves.MoveStep.ADMISSION_TO_STOP] = time.monotonic() - batch.admitted_at
        stopped: StopResult | None = None
        timing = moves.member_step_times.set(attempt.step_times)
        try:
            stopped = _stop_move(attempt, move_deadline)
            move_member(session, attempt, stopped, reporting, defer_workers, policies)
        except Exception as error:
            try:
                outcome = batch.results.get(session)
                if isinstance(outcome, ClaudeUp):
                    print(f"{session}: could not record the move: {error}", file=sys.stderr)
                elif isinstance(stopped, (Stopped, NotRunning)):
                    outcome = ResumePending(stopped.session_id, target, str(error))
                    batch.results[session] = outcome
                    if session in units and attempt.launched is None:
                        batch.recovering.add(session)
                else:
                    finish_stop_failure(session, StopFailed(attempt.target.identity, str(error)))
                    return
                _write_move_progress(batch, session, outcome,
                                     confirmed_stopped=isinstance(stopped, Stopped) and attempt.launched is None,
                                     resume_command=attempt.resume_command, late_resume=attempt.late_resume)
            finally:
                locks[session].lock.close()
                attempt.claim_renewals.close()
        finally:
            moves.member_step_times.reset(timing)
            if session in batch.recovering:
                pending = batch.results[session]
                if isinstance(pending, ResumePending):
                    _ = _early_exit(pending.session_id, "", target, 0.0, requester=requester, why=why, failure=pending.reason)

    def delivered_message(identity: str, attempt: MoveStopAttempt,
                          delivery: Future[moves.MoveResumeMessage]) -> moves.MoveResumeMessage:
        try:
            message = delivery.result()
        except Exception as error:
            print(f"{identity}: {error}. Run {attempt.resume_command}", file=sys.stderr)
            return moves.MoveResumeMessage.UNCONFIRMED
        if message is moves.MoveResumeMessage.UNCONFIRMED:
            print(f"{identity}: resume message unconfirmed. Run {attempt.resume_command}", file=sys.stderr)
        return message

    def move_member(session: str, attempt: MoveStopAttempt, stopped: StopResult,
                    reporting: ReportMoveFailureNow | DeferredUnitMoveFailure, defer_workers: bool,
                    policies: Mapping[StaffId, worker_panes.CheckedRolePolicy]) -> None:
        with ExitStack() as locks_held:
            with moves.time_step(moves.MoveStep.PROGRESS_LOCK_WAIT):
                _ = locks_held.enter_context(batch.progress_lock)
            batch.member_step_times.setdefault(session, {}).update(attempt.step_times)
            if isinstance(stopped, (Stopped, NotRunning)) and not isinstance(attempt.request, MoveRequestNotRecorded):
                with moves.time_step(moves.MoveStep.PROGRESS_PUBLISH,
                                     exclude=(moves.MoveStep.PROGRESS_FILE_LOCK_WAIT,)):
                    _write_move_progress(batch, session, MemberStopConfirmed())
        if isinstance(stopped, (StopFailed, SessionNotFound)):
            finish_stop_failure(session, stopped)
            return
        identity = stopped.session_id
        if isinstance(attempt.request, MoveRequestNotRecorded):
            finish_stop_failure(session, StopFailed(identity, "the move request was not recorded"))
            return
        try:
            with moves.time_step(moves.MoveStep.PROMPT_RETIRE):
                _retire_prompt(identity)
            resumed = resume_stopped(identity, attempt, reporting, defer_workers=defer_workers, policies=policies)
        except Exception as error:
            resumed = ResumeFailed(identity, str(error))
        with batch.progress_lock:
            batch.member_step_times.setdefault(session, {}).update(attempt.step_times)
        # Later writes report the outcome. They are outside start preparation.
        _ = moves.member_step_times.set(moves.OutsideMemberMove.INACTIVE)
        prompt_refused = isinstance(resumed, PauseMovePromptRefused)
        if isinstance(resumed, (ClaudeUp, MoveTargetNotReached, moves.MoveSuperseded)):
            outcome = resumed
        elif isinstance(resumed, SessionNotFound):
            outcome = ResumePending(identity, target, "session has no tab after stop")
        else:
            outcome = ResumePending(identity, target, resumed.reason)
        locked = locks[session]
        if isinstance(outcome, ClaudeUp):
            try:
                _complete_recovered_restart(locked, outcome, batch)
            except Exception as error:
                print(f"{session}: could not record the move: {error}", file=sys.stderr)
        message = None
        turn: MoveTurn | None = None
        delivery: Future[moves.MoveResumeMessage] | None = None
        if attempt.opening is not None or (isinstance(outcome, ClaudeUp) and attempt.turn is not None):
            locked.lock.close()
        if attempt.opening is not None:
            _write_move_progress(batch, session, MemberStopConfirmed(), resume_command=attempt.resume_command)
            delivery = _start_delivery(attempt.opening)
            if isinstance(outcome, ClaudeUp) and attempt.opening_turn is not None:
                turn = _answer_before_delivery(delivery, attempt.opening_turn.for_session(outcome.session_id))
            if turn is None:
                message = delivered_message(identity, attempt, delivery)
        director = deferred_workers.get(session)
        if isinstance(outcome, ClaudeUp) and director is not None:
            from scripts.agents import restart

            locked.lock.close()
            try:
                restart.restore_profile_move_workers(director.id)
            except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                outcome = ResumePending(identity, target, str(error))
        turn = turn or attempt.turn
        observed_turn = isinstance(outcome, ClaudeUp) and turn is not None
        if isinstance(outcome, ClaudeUp) and turn is not None:
            failure = turn.observe(outcome, move_deadline, requester, why)
            if failure:
                outcome = MoveTurnPending(identity, target, failure)
        if isinstance(outcome, ClaudeUp):
            batch.results[session] = outcome
            if isinstance(attempt.claim, moves.MemberMoveClaim) and attempt.claim.authority_generation:
                locked.lock.close()
            try:
                if not attempt.finish_group_admission():
                    outcome = ResumePending(identity, target, "move completion unconfirmed")
            except (OSError, ValueError, subprocess.SubprocessError):
                outcome = ResumePending(identity, target, "move completion unconfirmed")
        batch.results[session] = outcome
        attempt.claim_renewals.close()
        request = attempt.request
        if not isinstance(request, MoveRequestNotRecorded):
            _record_move_outcome(request.journal, outcome)
        if isinstance(outcome, (ClaudeUp, MoveTargetNotReached)):
            _remove_latest_move(locked.identity, batch.request_id)
        if isinstance(outcome, ClaudeUp):
            batch.record_member_step(session, moves.MoveStep.COUNT, began)
        _write_move_progress(batch, session, outcome,
                             confirmed_stopped=(isinstance(outcome, ResumePending) and isinstance(stopped, Stopped)
                                                and attempt.launched is None and turn is None
                                                and not isinstance(resumed, RegistrationUnconfirmed)),
                             resume_command=attempt.resume_command, late_resume=attempt.late_resume)
        locked.lock.close()
        if isinstance(outcome, (ClaudeUp, MoveTargetNotReached)) and locked.identity in batch.queued:
            _leave_hand_queue(batch, locked.identity)
        if message is not None:
            _record_resume_message(batch, session, message)
        if isinstance(outcome, ClaudeUp) and turn is not None:
            _ = watches.submit(_watch_resume, outcome.session_id, outcome.pane_id, outcome.account, turn.live, requester, why,
                               move_batch=batch.request_id)
        elif attempt.launched is not None and not observed_turn:
            account = outcome.account if isinstance(outcome, MoveTargetNotReached) else target
            watched = outcome.session_id if isinstance(outcome, ClaudeUp) else identity
            _ = watches.submit(_watch_resume, watched, attempt.launch_pane, account, attempt.launched, requester, why,
                               move_batch=batch.request_id)
        elif isinstance(resumed, RegistrationUnconfirmed):
            from scripts.production import showrunners

            row = attempt.target.member.staff_row(admitted_record)
            parent = admitted_record.parent_of(row) if row is not None and base_kind(row.kind) == "unit" else None
            recipient = parent.name if parent is not None else requester
            if recipient:
                try:
                    print(showrunners.tell(recipient, f"resume-registration-{identity}-{uuid4().hex}",
                                           resumed.reason, sender="shutdown"))
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    print(f"{identity}: could not tell showrunner: {error}", file=sys.stderr)
        elif not observed_turn and session in units and isinstance(outcome, ResumePending) and not prompt_refused:
            batch.recovering.add(session)
        if delivery is not None and message is None:
            # The session answered first. Its move already counts, and its resume message still follows.
            _record_resume_message(batch, session, delivered_message(identity, attempt, delivery))

    launch_names_seconds = 0.0

    def start_stops(group: Mapping[str, MoveStopTarget], pool: ThreadPoolExecutor) -> None:
        nonlocal launch_names_seconds
        if trust_failures:
            for session, plan in group.items():
                if session in trust_failures:
                    failures[session] = StopFailed(plan.identity, trust_failures[session])
            group = {session: plan for session, plan in group.items() if session not in failures}
            if not group:
                return
        _record_launches([plan.member.reference for plan in group.values()])
        names_started = time.monotonic()
        try:
            names = LaunchNames.read()
            if any(isinstance(plan.source, LiveMoveSource) and plan.source.pane is not None for plan in group.values()):
                _ = names.history, names.labels
        except Exception as error:
            failures.update((session, StopFailed(plan.identity, f"could not record the move request: {error}"))
                            for session, plan in group.items())
            return
        finally:
            launch_names_seconds += time.monotonic() - names_started
        staff_group = {session: plan for session, plan in group.items()
                       if plan.member.staff_row(admitted_record) is not None}
        fences, preflight_failures, remote_checked = _group_admission_preflight(
            batch, staff_group, locks, target, admitted_record)
        failures.update(preflight_failures)
        for session, plan in group.items():
            attempt = MoveStopAttempt(plan, partial(_prepare_move_request, session, plan, target, why, cause,
                                                    source_accounts.get(session, ""), names, batch),
                                      group_intent=batch.intent if isinstance(batch.intent, moves.SelectedGroupMove) else None,
                                      batch_id=batch.request_id, worker_reads=reads,
                                      retry_command=_move_lock_command(batch, plan.identity, target),
                                      fence=fences.get(session, BaseMoveAdmission.BASE),
                                      remote_checked=session in remote_checked,
                                      workers_pool=batch.intent is moves.ExplicitMoveTarget.GROUP_ACCOUNT
                                      and target.startswith("codex"),
                                      triggered_at=batch.preparation.triggered_at
                                      if prepare is not None and batch.preparation is not None else None,
                                      scheduled=ScheduledStop(settings, Event()) if settings is not None
                                      else UnscheduledStop.NONE)
            if isinstance(plan.source, LiveMoveSource) and plan.source.pane is not None:
                attempt.names = names
            attempts[session] = attempt
            _ = renewals.callback(attempt.claim_renewals.close)
            if session in failures or not isinstance(plan.source, StoppedMoveSource):
                continue
            try:
                attempt.record_request()
                with attempt.admission():
                    attempt.record_admission()
            except moves.GroupAdmissionClosed as error:
                failures[session] = (moves.MoveStoppedByUser(plan.identity) if str(error) == moves.USER_STOP_REASON
                                     else StopFailed(plan.identity, str(error)))
            except (MoveRequestRefused, OSError, ValueError, subprocess.SubprocessError) as error:
                failures[session] = StopFailed(plan.identity, str(error))

        role_failures: dict[str, StopFailed] = {}
        needs_role: dict[str, MoveStopTarget] = {}
        for session, plan in group.items():
            if session in preflight_failures:
                continue
            row = plan.member.staff_row(admitted_record)
            if row is None or base_kind(row.kind) != "worker":
                continue
            try:
                if pane_record.publication_for_session(plan.identity, record=admitted_record) is None:
                    needs_role[session] = plan
            except (OSError, ValueError) as error:
                role_failures[session] = StopFailed(plan.identity, str(error))
        if needs_role:
            try:
                record = staff.initial_snapshot()
            except (OSError, ValueError) as error:
                for session, plan in needs_role.items():
                    role_failures[session] = StopFailed(plan.identity, f"anomaly: cannot read worker role: {error}")
            else:
                for session, plan in needs_role.items():
                    row = plan.member.staff_row(record)
                    if row is None or base_kind(row.kind) != "worker":
                        continue
                    policy = worker_panes.checked_role_policy(worker_panes.dispatch_role(row), member=row)
                    if isinstance(policy, worker_panes.StartRefused):
                        role_failures[session] = StopFailed(plan.identity, f"{policy.reason.value}: {policy.detail}")
                    else:
                        worker_policies[row.current_session] = policy
        role_failures.update(_unit_restart_refusals(
            {session: plan for session, plan in group.items() if session not in failures and session not in role_failures},
            admitted_record, read_owners=read_unit_owners if prepare is not None else None))
        for session, failure in role_failures.items():
            attempt = attempts[session]
            if isinstance(attempt.request, MoveRequestNotRecorded):
                try:
                    attempt.record_request()
                except MoveRequestRefused as error:
                    print(f"{failure.session_id}: {error}", file=sys.stderr)
            failures[session] = failure
        if (cause == "by hand" and batch.intent is moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
                and isinstance(label, note_file.NumberedAccountLabel) and label.tool == "claude"):
            for session, plan in group.items():
                row = plan.member.staff_row(admitted_record)
                if session in failures or row is None or row.kind == "session":
                    continue
                try:
                    test_member = is_test_kind(row.kind)
                    locked = locks[session]
                    if not role_map.is_role_map_host():
                        try:
                            request = moves.read_latest_request(plan.identity)
                            locked.lock.close()
                            with accounts.worker_moves_remote_checks():
                                fence = fences.get(session)
                                if not test_member and fence is not None and not fence.revision and not fence.authority_generation:
                                    moves.write_base_member_pin(row.id, moves.member_group(row), label.label)
                                elif not moves.pin_member(row.id, moves.member_group(row), label.label,
                                                          test_member=test_member,
                                                          expected_revision=fence.revision if fence else ""):
                                    raise moves.GroupAdmissionClosed("The account selection changed.")
                            _relock_move_row(locked, target)
                            latest = moves.read_latest_request(plan.identity)
                            if latest != request or (isinstance(latest, moves.LatestMoveRequest)
                                    and isinstance(request, moves.LatestMoveRequest) and latest.generation != request.generation):
                                raise moves.GroupAdmissionClosed("The hand move no longer owns this request.")
                        except staff.StaffRefused as error:
                            failures[session] = StopFailed(plan.identity, f"could not record the account pin: {error}")
                    else:
                        _ = moves.pin_member(row.id, moves.member_group(row), label.label, test_member=test_member)
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    failures[session] = StopFailed(plan.identity, f"could not record the account pin: {error}")
        for session in group:
            if session in failures:
                continue
            attempt = attempts[session]
            scheduled = attempt.scheduled
            wait_until = (_move_lookup_deadline(move_deadline, settings=scheduled.settings)
                          if isinstance(scheduled, ScheduledStop) else math.inf)
            row = attempt.target.member.staff_row(admitted_record)
            if row is not None and base_kind(row.kind) == "unit":
                units[session] = DeferredUnitMoveFailure(admitted_record.qualified_name(row))
            if (row is not None and is_test_kind(row.kind) and base_kind(row.kind) in ("unit", "showrunner")
                    and not isinstance(row.paused, staff.Paused) and admitted_record.children(row.id, "worker")
                    and not role_map.is_role_map_host()):
                deferred_workers[session] = row
            submitted[session] = pool.submit(run_member, session, attempt,
                units.get(session, _REPORT_MOVE_FAILURE_NOW), session in deferred_workers, dict(worker_policies))
            if isinstance(scheduled, ScheduledStop):
                start_reads()
                _ = scheduled.signal_or_exit.wait(max(0.0, wait_until - monotonic()))
        if submitted:
            start_reads()

    with (ThreadPoolExecutor(max_workers=len(selected)) as watches,
          ThreadPoolExecutor(max_workers=len(selected)) as pool):
        if prepare is None:
            start_stops(plans, pool)
        else:
            assert settings is not None
            prepare_row = prepare
            watch = MoveHolderWatch(batch, settings, watches, local=True)

            checked_for_alerts: set[str] = set()

            def admit(rows: list[str]) -> bool:
                for session in rows:
                    try:
                        prepared = prepare_row(session)
                        stopping = isinstance(prepared, RowHeld) and _group_stop_requested(batch)
                        if not isinstance(prepared, RowHeld) or stopping:
                            watch.take(session)
                        if isinstance(prepared, RowHeld):
                            if stopping:
                                result = moves.MoveStoppedByUser(prepared.identity)
                                batch.results[session] = result
                                _write_move_progress(batch, session, result)
                            else:
                                _show_row_wait(batch, prepared, target)
                                watch.record(session, prepared)
                        elif isinstance(prepared, MoveStopTarget):
                            _write_move_progress(batch, session, moves.MemberMoving(datetime.now(timezone.utc), target))
                            start_stops({session: prepared}, pool)
                        else:
                            _write_move_progress(batch, session, prepared)
                            batch.results[session] = prepared
                    except Exception as error:
                        watch.take(session)
                        identity = batch.native_sessions.get(session, session)
                        failure = StopFailed(identity, str(error))
                        if session in submitted:
                            # A submitted stop can still need a restart.
                            print(f"{identity}: could not track the stop: {error}", file=sys.stderr)
                        elif session in attempts:
                            failures[session] = failure
                        else:
                            _write_move_progress(batch, session, failure)
                            batch.results[session] = failure
                            if row := locks.get(session):
                                row.lock.close()

                    if session in failures:
                        finish_stop_failure(session, failures.pop(session))
                if watch.held:
                    finished = {key for key in batch.results.copy() if key not in submitted or submitted[key].done()}
                    if finished - checked_for_alerts:
                        _try_pending_alert(batch, batch.launch_entries, finished=finished - checked_for_alerts)
                        checked_for_alerts.update(finished)
                return False

            try:
                _ = admit(selected)
                while watch.held and _await_row_operation(batch.deadline):
                    _ = admit(list(watch.held))
                if watch.held:
                    _retry_hung_rows(watch, admit, settings)
            finally:
                watch.cancel()
            _finish_held_rows(watch)

        for session, failure in failures.items():
            finish_stop_failure(session, failure)
        for session, future in submitted.items():
            try:
                future.result()
            except Exception as error:
                print(f"{session}: could not finish the failed move: {error}", file=sys.stderr)
    if launch_names_seconds and isinstance(batch.progress, MoveBatchProgress):
        batch.progress.record_step(moves.MoveStep.LAUNCH_NAMES, launch_names_seconds)
    if prepare is not None:
        _report_recovered_rows(batch)
    return [batch.results[session] for session in selected]


def move(session: str, target: str, *, why: str) -> MoveResult:
    return move_sessions([session], target, why=why)[0]


class ConsoleRetryStarted:
    """The detached hand move started."""


@dataclass(frozen=True)
class ConsoleRetryRefused:
    reason: str | moves.MoveRetryRefusal


def start_console_retry(batch_id: str, reference: str) -> ConsoleRetryStarted | ConsoleRetryRefused:
    """Start a plain hand move for the recorded member and destination."""
    try:
        move = moves.visible_move_progress(moves.read_tracked_move(batch_id))
    except (FileNotFoundError, ValueError, RecursionError):
        return ConsoleRetryRefused("The move batch is unavailable.")
    member = next((row for row in move.members if row.member.reference == reference), None)
    if (member is None or member.kind is moves.MoveMemberKind.REQUEST
            or not isinstance(member.state, moves.MemberMoveFailed)):
        return ConsoleRetryRefused("This batch has no failed move for that member.")
    target = member.state.target
    if not isinstance(target, str):
        return ConsoleRetryRefused("This move has no recorded destination.")
    route = accounts.recorded_move_route(move.machine)
    if route is not None:
        try:
            _ = role_map.ssh_role_map(("group-move-retry-start", batch_id, reference), machine=route.alias)
        except role_map.RemoteCommandRefused as error:
            for reason in moves.MoveRetryRefusal:
                if reason.value == str(error):
                    return ConsoleRetryRefused(reason)
            raise
        return ConsoleRetryStarted()
    if member.kind is moves.MoveMemberKind.STAFF and accounts.pane_move_worker(reference, target) is not None:
        _ = _detach(["console-move-worker", batch_id, reference, target, "--why", _MOVE_RETRY_REASON], "move",
                    program=Path(accounts.__file__), initiator=moves.MoveInitiator.CONSOLE)
        return ConsoleRetryStarted()
    token = _console_retry.set(batch_id)
    try:
        _ = _detach(_retry_batch_arguments(reference, target), "move", initiator=moves.MoveInitiator.CONSOLE)
    finally:
        _console_retry.reset(token)
    return ConsoleRetryStarted()


def accept_console_retry(batch_id: str, reference: str) -> None:
    """Report a refused retry through the Accounts command."""
    result = start_console_retry(batch_id, reference)
    if isinstance(result, ConsoleRetryRefused):
        reason = result.reason
        raise accounts.AccountsError(reason.value if isinstance(reason, moves.MoveRetryRefusal) else reason)


def _load_batch_modules() -> None:
    """Load deferred move modules before the batch can wait."""
    for name in (
        # Restart imports this module. Worker restore also uses deferred imports.
        "scripts.agents.restart",
        "scripts.production.worker",
        "scripts.agents.inventory",
        "scripts.herdr.turn_end",
        "scripts.direct.assign",
        "scripts.direct.remove_run_scratch",
        "scripts.lint.tmp_sweep",
        "scripts.message.failed_lookup",
        "scripts.message.send",
        "scripts.message.roster",
        # Stops retire prompts. Failed starts can enter the unit watchdog.
        "scripts.production.unit_lookup",
        "scripts.production.stall_watch",
        "scripts.production.staff_sources",
        "scripts.accounts.unit_watchdog",
        "scripts.maintenance.settings",
        "scripts.whoami.quota_alert",
        "scripts.message.process_table",
        "scripts.production.unit_names",
        # Launches can need these modules to check the target environment.
        "scripts.lib.copy_record",
        # Automatic moves use the admission queue and verify process records.
        "scripts.build_queue.admission_client",
        "scripts.build_queue.admission_protocol",
        "scripts.build_hold.owning_session",
        "scripts.build_hold.override_guard",
        "scripts.direct.step_record",
    ):
        _ = import_module(name)


def _pending_move_line(result: moves.MoveWaitingForRow | moves.MoveInProgress) -> str:
    status = f"Move pending: {result.reason}." if isinstance(result, moves.MoveWaitingForRow) else "Move pending."
    return status + _move_retry_advice(result.command)


def _print_retry_result(result: MoveResult) -> int:
    if isinstance(result, SessionNotFound):
        print("Removed the pending move for a session that no longer exists.")
        return 0
    if isinstance(result, moves.MoveSuperseded):
        print(f"not moved: {result.reason}")
        return 0
    if isinstance(result, (moves.MoveWaitingForRow, moves.MoveInProgress)):
        print(_pending_move_line(result))
        return 1
    if isinstance(result, (ClaudeUp, MoveHandedOff)):
        return 0
    if isinstance(result, WorkerKeptStopped):
        print(accounts.move_result_line(result))
        return 0
    print(f"Move failed: {result.reason}", file=sys.stderr)
    return 1


def _pending_target(target: str) -> tuple[str, moves.FollowGroupAccount | moves.ExplicitMoveTarget]:
    if target.startswith("group:"):
        group = target.removeprefix("group:")
        if group not in accounts.CLAUDE_GROUPS:
            raise ValueError("invalid pending move group")
        return "", moves.FollowGroupAccount(group)
    return target, moves.ExplicitMoveTarget.REQUESTED_ACCOUNT


@dataclass(frozen=True)
class MoveStillPending:
    account: str
    intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget
    operation: str = ""


def _pending_destination(identity: str, destination: str,
                         request: moves.LatestMoveRequest | LegacyMoveReport, *,
                         member: StaffId | None = None,
                         authority: moves.AuthorityGroupClaim | None = None) -> MoveStillPending:
    if authority is not None and isinstance(request, moves.LatestMoveRequest):
        return MoveStillPending(authority.admission.target, moves.ExplicitMoveTarget.GROUP_ACCOUNT, operation=request.request_id)
    if isinstance(request, moves.LatestMoveRequest):
        group = request.explicit_group_scope or destination.startswith("group:")
        if member is not None:
            claim = moves.native_group_claim(member, identity)
            if (isinstance(claim, moves.MemberMoveClaim) and claim.request.operation == request.request_id
                    and (group or claim.request.account == destination)):
                scope = moves.ExplicitMoveTarget.GROUP_ACCOUNT if group else moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
                return MoveStillPending(claim.request.account, scope, operation=request.request_id)
        if group:
            admitted = moves.group_admission_target(request.request_id, identity)
            if admitted is not None:
                return MoveStillPending(admitted, moves.ExplicitMoveTarget.GROUP_ACCOUNT)
    target, intent = _pending_target(destination)
    if isinstance(intent, moves.FollowGroupAccount):
        target = accounts.current_move_account(intent.group)
    elif isinstance(request, moves.LatestMoveRequest) and request.explicit_group_scope:
        intent = moves.ExplicitMoveTarget.GROUP_ACCOUNT
    return MoveStillPending(target, intent)


def _reconcile_move(identity: str, name: str, destination: str, request: moves.LatestMoveRequest | LegacyMoveReport
                     ) -> MoveStillPending | ClaudeUp | SessionNotFound | StopFailed:
    try:
        authority = None
        if (isinstance(request, moves.LatestMoveRequest)
                and (request.explicit_group_scope or destination.startswith("group:")) and not role_map.is_role_map_host()):
            member = next((row for row in _local_move_rows() if row.current_session == identity), None)
            if member is not None:
                try:
                    checked = moves.read_authority_group_claim(member.id, request.request_id)
                except role_map.RemoteCommandRefused:
                    checked = None
                if checked is not None and checked.admission.identity == identity:
                    authority = checked
        with ExitStack() as lock:
            record = lock.enter_context(staff.session_operation(identity, native_key=moves.native_row_key(identity)))
            if isinstance(request, moves.LatestMoveRequest):
                current = moves.read_latest_request(identity)
                if not isinstance(current, moves.LatestMoveRequest) or current != request:
                    return moves.MoveSuperseded(identity)
                request = current
            owner = record.by_current_session(identity)
            member_id = owner.id if owner is not None else None
            pending = _pending_destination(identity, destination, request, member=member_id, authority=authority)
            member = (_staff_move_member(owner.id, record) if owner is not None
                      else ResolvedMoveMember(pane_launch.NativeLaunchReference(identity), name))
            source = _read_move_source(member, identity, record, check_presence=True)
            if isinstance(source, StopFailed):
                return source
            paused_director = (isinstance(request, moves.LatestMoveRequest) and owner is not None
                               and base_kind(owner.kind) in ("unit", "showrunner") and isinstance(owner.paused, staff.Paused))
            if isinstance(source, SessionNotFound) or (isinstance(source, LiveMoveSource)
                    and source.session.account == pending.account and not paused_director):
                if isinstance(request, moves.LatestMoveRequest):
                    if member_id is not None:
                        claim = moves.native_group_claim(member_id, identity)
                        generation = authority.generation if authority is not None else 0
                        if isinstance(claim, moves.MemberMoveClaim) and claim.request.operation == request.request_id:
                            generation = generation or claim.authority_generation
                        if generation:
                            lock.close()
                            with accounts.worker_moves_remote_checks():
                                finished = moves.finish_authority_member_move(member_id, request.request_id, generation)
                            if not finished:
                                return StopFailed(identity, "move completion unconfirmed")
                        if isinstance(claim, moves.MemberMoveClaim) and claim.request.operation == request.request_id:
                            _ = moves.finish_member_move(member_id, claim)
                    moves.remove_latest_request(identity, request.request_id)
                return source if isinstance(source, SessionNotFound) else source.session
            return pending
    except staff.StaffRefused as error:
        command = moves.RETRY_COMMAND if identity and isinstance(request, moves.LatestMoveRequest) else ""
        return moves.MoveWaitingForRow(identity, str(error), command)
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return StopFailed(identity, str(error))


def _local_move_rows() -> tuple[StaffRow, ...]:
    try:
        return staff.local_snapshot().rows
    except staff.StaffUnreadable:
        return ()


def _retained_move_rows(request_id: str) -> tuple[StaffRow, ...]:
    return _local_move_rows() if moves.has_pending_member_move(request_id) else ()


def _pending_move_command(command: str, request_id: str, native_session: str = "") -> int:
    code = 0
    found = False
    announced = False
    seen: set[str] = set()

    def reconcile(member: moves.MoveMember, destination: str,
                  request: moves.PendingMoveRequest | LegacyMoveReport) -> None:
        nonlocal code, found, announced
        identity = member.reference
        if identity in seen:
            return
        seen.add(identity)
        current = request.request if isinstance(request, moves.PendingMoveRequest) else request
        state = _reconcile_move(identity, member.name, destination, current)
        if isinstance(state, moves.MoveWaitingForRow) and command != "result" and isinstance(current, moves.LatestMoveRequest):
            # The retry is a user command, so it waits for the busy row in move_sessions.
            try:
                member_id = next((row.id for row in _local_move_rows()
                                           if row.current_session == identity), None)
                state = _pending_destination(identity, destination, current, member=member_id)
            except (OSError, ValueError) as error:
                state = StopFailed(identity, str(error))
        if isinstance(state, moves.MoveSuperseded) and native_session:
            print(f"{identity}: {state.reason}", file=sys.stderr)
            code = 1
            return
        if isinstance(state, (ClaudeUp, moves.MoveSuperseded)):
            return
        found = True
        if isinstance(state, SessionNotFound):
            action = "Removed the pending move" if isinstance(request, moves.PendingMoveRequest) else "Skipped a legacy move"
            print(f"{member.name}: {action} for a session that no longer exists.")
        elif isinstance(state, StopFailed):
            reason = " ".join(state.reason.splitlines())
            advice = _move_retry_advice(state.command) if isinstance(state, moves.MoveWaitingForRow) else ""
            print(f"{member.name}: could not check the pending move: {reason}.{advice}", file=sys.stderr if not advice else sys.stdout)
            code = 1
        elif isinstance(request, LegacyMoveReport):
            target = state.intent if isinstance(state.intent, moves.FollowGroupAccount) else state.account
            print(f"{member.name}: start a new move with {moves.batch_move_command(identity, target)}")
        elif command == "result":
            print(f"{member.name}: {destination}")
        else:
            if not announced:
                print("The retry resumes the original move request." if state.operation
                      else "The retry starts a new move request.")
                announced = True
            result, = move_sessions([identity], state.account, why=_MOVE_RETRY_REASON, request=request, intent=state.intent,
                                    user_command=True, operation=state.operation)
            code |= _print_retry_result(result)

    def retained(row: StaffRow) -> None:
        nonlocal code, found
        if row.current_session in seen:
            return
        request = moves.retained_group_retry(row)
        if not isinstance(request, moves.PendingMoveRequest) or (request_id and request.request.request_id != request_id):
            return
        found = True
        if command == "result":
            print(f"{row.name}: {request.request.target}")
            return
        result, = move_sessions([row.current_session], request.request.target, why=_MOVE_RETRY_REASON,
                                intent=moves.ExplicitMoveTarget.GROUP_ACCOUNT, user_command=True)
        if isinstance(result, ClaudeUp) and result.account == request.request.target:
            moves.discard_pending_member_move(row.id, request.request.request_id)
        code |= _print_retry_result(result)

    try:
        if native_session:
            exact = moves.read_pending_move_request(native_session)
            if isinstance(exact, moves.PendingMoveRequest) and exact.request.request_id == request_id:
                reconcile(exact.member, exact.request.target, exact)
                return code
            owner = next((row for row in _retained_move_rows(request_id) if row.current_session == native_session), None)
            if owner is not None:
                retained(owner)
            if found:
                return code
            print(f"{native_session}: no matching pending move request", file=sys.stderr)
            return 1
        for item in sorted(moves.pending_move_requests(), key=lambda item: item.member.name):
            if not request_id or item.request.request_id == request_id:
                reconcile(item.member, item.request.target, item)
        for row in _retained_move_rows(request_id):
            retained(row)
        for batch_id in (request_id,) if request_id else moves.legacy_batch_ids():
            try:
                saved = moves.read_batch_result(batch_id)
            except FileNotFoundError:
                continue
            except (OSError, ValueError, RecursionError):
                print(f"Could not read legacy move report {batch_id}.json.", file=sys.stderr)
                code = 1
                continue
            if not saved.pending:
                continue
            record = staff.initial_snapshot()
            entries = pane_record.read_strict(herdr.shared_session())
            destination = f"group:{saved.target.group}" if isinstance(saved.target, moves.FollowGroupAccount) else saved.target
            for member in saved.pending:
                resolved = _batch_member(member.reference, record, entries)
                owner = resolved.staff_row(record)
                identity = str(owner.current_session) if owner is not None else resolved.reference
                reconcile(moves.MoveMember(identity, member.name), destination, LegacyMoveReport())
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        print(f"shutdown: could not read the move requests: {error}", file=sys.stderr)
        return 1
    if not found and not code:
        print("No sessions need a move.")
    return code


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    batch = commands.add_parser("batch")
    _ = batch.add_argument("--requester", default="")
    _ = batch.add_argument("--target", default="")
    _ = batch.add_argument("--why", default="account move")
    _ = batch.add_argument("--cause", choices=("by hand", "refusal", "auto", "credits off"), default="by hand")
    _ = batch.add_argument("--warn-seconds", type=int, default=0)
    _ = batch.add_argument("--source-account", action="append", default=[])
    _ = batch.add_argument("--request-id", default="", help=argparse.SUPPRESS)
    _ = batch.add_argument("--group", choices=accounts.CLAUDE_GROUPS, help=argparse.SUPPRESS)
    _ = batch.add_argument("--selection-id", default="", help=argparse.SUPPRESS)
    _ = batch.add_argument("--explicit-group-scope", action="store_true", help=argparse.SUPPRESS)
    _ = batch.add_argument("--user-command", action="store_true", help=argparse.SUPPRESS)
    _ = batch.add_argument("--move-deadline", type=float, help=argparse.SUPPRESS)
    _ = batch.add_argument("--restart", action="store_true", help=argparse.SUPPRESS)
    _ = batch.add_argument("--scheduled-trigger", type=float, help=argparse.SUPPRESS)
    _ = batch.add_argument("--scheduled-parent", type=int, help=argparse.SUPPRESS)
    # The log path is the same file as the log descriptor, so the batch writes through the path.
    _ = batch.add_argument("--log-fd", type=int, help=argparse.SUPPRESS)
    _ = batch.add_argument("--ready-fd", type=int, help=argparse.SUPPRESS)
    _ = batch.add_argument("--notify-systemd", action="store_true", help=argparse.SUPPRESS)
    _ = batch.add_argument("--staff-member", action="append", default=[], help=argparse.SUPPRESS)
    _ = batch.add_argument("--log", type=Path)
    _ = batch.add_argument("--preload-restarted", action="store_true", help=argparse.SUPPRESS)
    _ = batch.add_argument("sessions", nargs="+")
    retry = commands.add_parser("retry")
    _ = retry.add_argument("id", nargs="?", default="")
    _ = retry.add_argument("native_session", nargs="?")
    result_command = commands.add_parser("result")
    _ = result_command.add_argument("id", nargs="?", default="")
    stay = commands.add_parser("stay")
    for option in ("session", "pane", "account", "generation"):
        _ = stay.add_argument("--" + option, required=True)
    _ = stay.add_argument("--requester", default="")
    _ = stay.add_argument("--why", default="")
    _ = stay.add_argument("--move-batch", default="", help="the account move that started this process")
    _ = stay.add_argument("--pid", type=int, required=True)
    _ = stay.add_argument("--failure-id")
    _ = stay.add_argument("--failure-deadline", type=float, default=math.inf)
    _ = stay.add_argument("--failure-kind", choices=("claude", "codex"), default="claude")
    _ = stay.add_argument("--confirm-only", action="store_true")
    _ = stay.add_argument("--log", type=Path, default=shutdown_state_root() / "stay.log")
    args = parser.parse_args(argv)
    command = cast(str, args.command)
    if command in ("retry", "result"):
        native_session = cast(str | None, args.native_session) if command == "retry" else None
        if native_session == "":
            retry.error("native_session must not be empty")
        return _pending_move_command(command, cast(str, args.id), native_session or "")
    # Even a directly invoked batch must not hand itself off a second time.
    for caller in _CALLER_IDS:
        _ = os.environ.pop(caller, None)
    if cast(str, args.command) == "stay":
        identity = cast(str, args.session)
        account = cast(str, args.account)
        pid = cast(int, args.pid)
        generation = cast(str, args.generation)
        log = cast(Path, args.log)
        failure_id = cast(str | None, args.failure_id)
        failure_stay: FailureStayDeadline | shutdown_failures.NoActiveRestartFailure | FailureStaySource
        if failure_id:
            at = cast(float, args.failure_deadline)
            if not math.isfinite(at):
                stay.error("a failure ID requires its stay deadline")
            failure_stay = FailureStayDeadline(failure_id, at, cast(Literal["claude", "codex"], args.failure_kind))
        else:
            failure_stay = (FailureStaySource.CAPTURE if failure_id is None
                            else shutdown_failures.NoActiveRestartFailure())
        if cast(bool, args.confirm_only):
            if not isinstance(failure_stay, FailureStayDeadline):
                stay.error("a confirmation needs a failure ID")
            with log.open("a", encoding="utf-8") as output, redirect_stderr(output):
                _await_failure_stay(identity, account, pid, generation, failure_stay)
            return 0
        locks = shutdown_state_root() / "stays"
        locks.mkdir(parents=True, exist_ok=True)
        path = locks / (sha256(identity.encode()).hexdigest() + ".lock")
        with file_lock.exclusive(path, wait=False) as lock, log.open("a", encoding="utf-8") as output, redirect_stdout(output):
            if lock is file_lock.LockResult.BUSY:
                _ = output.write(f"{identity}: a stay check already holds this session\n")
                if isinstance(failure_stay, FailureStayDeadline):
                    _await_failure_stay(identity, account, pid, generation, replace(
                        failure_stay, at=max(failure_stay.at, monotonic() + conf.read("shutdown").number("stay_seconds"))))
                return 0
            cause = _check_stay(identity, cast(str, args.pane), account, pid, generation,
                                cast(str, args.requester), cast(str, args.why), failure_stay=failure_stay,
                                move_batch=cast(str, args.move_batch))
            _ = output.write(cause + "\n")
        return int(bool(cause))
    # The batch writes its output to the move log.
    group = cast(accounts.ClaudeGroup | None, args.group)
    target = cast(str, args.target)
    if not (target or group):
        batch.error("provide --target for an explicit move or --group for a group move")
    intent: moves.FollowGroupAccount | moves.ExplicitMoveTarget
    if group is not None:
        selection_id = cast(str, args.selection_id)
        intent = moves.SelectedGroupMove(group, selection_id) if selection_id else moves.FollowGroupAccount(group)
    elif cast(bool, args.explicit_group_scope):
        intent = moves.ExplicitMoveTarget.GROUP_ACCOUNT
    else:
        intent = moves.ExplicitMoveTarget.REQUESTED_ACCOUNT
    request_id = cast(str, args.request_id)
    user_command = cast(bool, args.user_command)
    initiator = (moves.MoveInitiator.CONSOLE if os.environ.pop(_MOVE_INITIATOR_ENV, "") == moves.MoveInitiator.CONSOLE.value
                 else moves.MoveInitiator.HAND)
    deadline = cast(float | None, args.move_deadline)
    triggered_at = cast(float | None, args.scheduled_trigger)
    scheduled_parent = cast(int | None, args.scheduled_parent)
    staff_members = frozenset(cast(list[str], args.staff_member))
    request: DetachedMoveRequest | NewMoveRequest
    if triggered_at is not None or scheduled_parent is not None:
        if (not request_id or not isinstance(intent, moves.SelectedGroupMove) or user_command or deadline is not None
                or cast(moves.MoveCause, args.cause) != "auto" or cast(int, args.warn_seconds) != 0
                or triggered_at is None or not 0 <= triggered_at <= monotonic()
                or scheduled_parent is None or scheduled_parent <= 0 or not role_map.is_role_map_host()):
            batch.error("a scheduled move requires an active local group selection")
        request = DetachedScheduledMove(request_id, staff_members, triggered_at)
    elif request_id and user_command:
        if deadline is None or not math.isfinite(deadline):
            batch.error("a detached hand move requires its original --move-deadline")
        request = DetachedHandMoveRequest(request_id, staff_members, deadline)
    else:
        if deadline is not None:
            batch.error("--move-deadline is only for a detached hand move")
        request = DetachedMoveRequest(request_id, staff_members) if request_id else _NEW_MOVE_REQUEST
    if not cast(bool, args.preload_restarted):
        ready_fd = cast(int | None, args.ready_fd)
        if isinstance(request, DetachedMoveRequest) and isinstance(intent, moves.FollowGroupAccount):
            try:
                _take_detached_group_progress(intent, request_id, scheduled_parent=scheduled_parent)
            except (OSError, ValueError, RecursionError) as error:
                print(f"batch startup: could not take group move progress: {error}", file=sys.stderr)
                if ready_fd is not None:
                    os.close(ready_fd)
                return 1
        if isinstance(request, DetachedHandMoveRequest):
            # Take each claim before confirming the handoff.
            for identity in cast(list[str], args.sessions):
                try:
                    if not moves.set_claim_owner(identity, request_id, _own_claim_owner()):
                        raise ValueError("the move request is no longer available")
                except (OSError, ValueError) as error:
                    print(f"{identity}: cannot take the move request: {error}", file=sys.stderr)
                    if ready_fd is not None:
                        os.close(ready_fd)
                    return 1
        try:
            notify_ready(ready_fd, systemd=cast(bool, args.notify_systemd), acknowledge=ready_fd is not None)
        except (OSError, ValueError) as error:
            print(f"batch startup: could not confirm readiness: {error}", file=sys.stderr)
            return 1
        if isinstance(request, DetachedMoveRequest) and not isinstance(intent, moves.FollowGroupAccount):
            try:
                record = moves.read_tracked_move(request_id)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, RecursionError) as error:
                print(f"shutdown: could not read move progress ({type(error).__name__})", file=sys.stderr)
            else:
                _publish_move_progress(replace(record, owner=_own_claim_owner()))
    log = cast(Path | None, args.log)
    if log is None:
        log = shutdown_state_root() / "move.log"
        log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("a", encoding="utf-8") as output, redirect_stdout(output):
        try:
            _load_batch_modules()
        except (ImportError, AttributeError) as error:
            if cast(bool, args.preload_restarted):
                raise
            print(f"batch startup: module preload failed ({type(error).__name__}); restarting in a new interpreter",
                  flush=True)
            if initiator is moves.MoveInitiator.CONSOLE:
                os.environ[_MOVE_INITIATOR_ENV] = initiator.value
            os.execv(sys.executable, [sys.executable, __file__, "batch", "--preload-restarted", *argv[1:]])
        results = move_sessions(cast(list[str], args.sessions), target,
                                why=cast(str, args.why), warn_seconds=cast(int, args.warn_seconds),
                                requester=cast(str, args.requester), cause=cast(moves.MoveCause, args.cause),
                                request=request, intent=intent, user_command=user_command, initiator=initiator,
                                restart=cast(bool, args.restart),
                                staff_members=tuple(staff.StaffId(member) for member in staff_members),
                                source_accounts={identity: label for item in cast(list[str], args.source_account)
                                                 for identity, _, label in (item.partition("="),)})
        for result in results:
            fields = asdict(result)
            if isinstance(result, moves.MoveSuperseded):
                fields["reason"] = f"not moved: {result.reason}"
            elif isinstance(result, (moves.MoveWaitingForRow, moves.MoveInProgress)):
                fields["reason"] = _pending_move_line(result)
            _ = output.write(json.dumps({"result": type(result).__name__, **fields}) + "\n")
    return int(any(not isinstance(result, (ClaudeUp, MoveHandedOff, WorkerKeptStopped)) for result in results))


if __name__ == "__main__":
    raise SystemExit(main())
