"""Stop live staff rows, then resume their current sessions in their saved tabs."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import errno
import io
import json
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from threading import Event, Lock
from dataclasses import dataclass, field, replace
from enum import Enum, IntEnum
from functools import cache, partial
from datetime import datetime, timezone
from pathlib import Path
from queue import SimpleQueue
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypedDict, cast, override
from importlib import import_module
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from scripts.herdr import pane_reader, herdr
from scripts.herdr import herdr_types
from scripts.message import sessions, codex_daemon, session_records
from scripts.production import staff, session_staff, worker_admission
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.accounts import accounts, moves
from scripts.claude_to_codex.sync import command_for_family
from scripts.lib import conf, limit_stops, models_registry, nix_env, operation_deadline, registry_rows, session_folder, session_footer, unit_runs, resume_message
from scripts.lib.atomic_file import create_text_atomic
from scripts.lib.script_envelope import script_prompt
from scripts.lib.transcripts import codex_transcript_homes, open_transcript, transcript_paths
from scripts.agents import worker_lifecycle, code_mode, member_account, member_launch, shutdown_failures, shutdown_record, pane_record
from scripts.agents.profile_switch_pane import NoSourcePane, ProfileSwitchPane as ProfileSwitchPane
from scripts.agents.stop_results import StopResult, Stopped, NotRunning, StopFailed, IdleRestartBusy, shutdown_state_root
from scripts.herdr import pane_launch
from scripts.direct import phase_reservation
from scripts.whoami import agent_accounts
from scripts.whoami.account import UnknownAccountName, UnreadableAccount, named_account_environment

# The step for an error with no known repair.
UNKNOWN_ERROR_STEP = "Nate sends this error to the top-level showrunner."

if TYPE_CHECKING:
    from scripts.herdr.worker_panes import AllWorkers, SelectedWorkerRows as WorkerRowSelection
    from scripts.production.worker import RestoreReport

class StopReadArguments(TypedDict, total=False):
    """Forward shared observations only when the caller supplies them."""

    codex: herdr.CodexConversations | None


class StopTargetArguments(StopReadArguments, total=False):
    """A named restart can receive the target generation before the signal."""

    on_target: Callable[[staff.SessionProcessGeneration], None]


class AgentLookupArguments(TypedDict):
    agent: str
    agent_name: NotRequired[str]
    retain_start: NotRequired[bool]


@dataclass(frozen=True)
class AllRestartAccounts:
    """Select rows without an account filter."""


ALL_RESTART_ACCOUNTS = AllRestartAccounts()
NO_RESTART_MESSAGE = herdr.NoOpeningPrompt()
DEFAULT_RESTART_CAUSE = "agents restart ran"


@dataclass(frozen=True)
class BulkCommand:
    verb: Literal["restart", "stop", "held-sessions"] = "restart"
    account: str | None = None
    all_rows: bool = False
    only: tuple[str, ...] = ()
    why: str = DEFAULT_RESTART_CAUSE
    dry_run: bool = False
    here: bool = False

    def arguments(self) -> list[str]:
        arguments: list[str] = [self.verb]
        if self.all_rows:
            arguments.append("--all")
        if self.only:
            only = ",".join(self.only)
            arguments.extend([f"--only={only}"] if only.startswith("-") else ["--only", only])
        if self.verb == "restart" and self.why != DEFAULT_RESTART_CAUSE:
            arguments.extend([f"--why={self.why}"] if self.why.startswith("-") else ["--why", self.why])
        if self.dry_run:
            arguments.append("--dry-run")
        if self.here:
            arguments.append("--here")
        if self.account:
            if self.verb == "stop":
                arguments.append("--account")
            arguments.append(self.account)
        return arguments

    def retry(self) -> str:
        return shlex.join(["agents", *self.arguments()])


def account_matches(kind: Literal["claude", "codex"], environment: dict[str, str],
                    account: accounts.AccountSelection) -> bool:
    if isinstance(account, accounts.NamedAccount):
        return kind == "claude" and Path(environment.get("CLAUDE_CONFIG_DIR") or
            accounts.main_config_dir()).expanduser().resolve() == account.dir.resolve()
    return kind == "codex" and Path(environment.get("CODEX_HOME") or
        accounts.accounts_home() / ".codex").expanduser().resolve() == account.home.resolve()


@dataclass(frozen=True)
class DirectorSwitchAdmission:
    """The existing director or producer role will retain its staff row."""


class UnreservedProfileStart(Enum):
    UNRESERVED = "unreserved"


@dataclass(frozen=True)
class NewProfileDestination:
    pane: ProfileSwitchPane
    marker: str
    record_start: Callable[[staff.StaffId], None]


@dataclass(frozen=True)
class SavedProfileDestination:
    pane: ProfileSwitchPane
    native: str


@dataclass(frozen=True)
class ProfileSourceRecovery:
    pane: ProfileSwitchPane
    native: str


type ProfileStart = UnreservedProfileStart | NewProfileDestination | SavedProfileDestination | ProfileSourceRecovery


@dataclass(frozen=True)
class ProfileSwitchLaunch:
    member: staff.StaffRow
    settings: models_registry.LaunchSettings
    account: accounts.AccountSelection
    directory: Path
    workspace: str
    title: str
    environment: dict[str, str]
    arguments: tuple[str, ...]
    admission: worker_admission.WorkerStartAllowed | DirectorSwitchAdmission
    start: ProfileStart = UnreservedProfileStart.UNRESERVED
    removed: frozenset[str] = herdr.NO_ENVIRONMENT_REMOVALS
    agent_name: str = ""

    @property
    def home(self) -> staff.SessionHome:
        return staff.SessionHome(self.account.dir if isinstance(self.account, accounts.NamedAccount) else self.account.home)


@dataclass(frozen=True)
class ProvedSwitchDestination:
    identity: staff.StaffId
    pane: str
    proof: staff.NativeOwnerStart


class ProfileDestinationNotStarted(ValueError):
    """The reserved destination has no running agent."""


class ProfileDestinationRejected(ValueError):
    """The destination runs with settings that fail native proof."""

    def __init__(self, identity: staff.StaffId, reason: str) -> None:
        super().__init__(reason)
        self.identity: staff.StaffId = identity


class ProfileWorkState(TypedDict):
    run: str
    dispatch_id: str
    dispatch_state: str
    accepted_messages: list[str]
    pending_messages: list[str]
    restart_held: bool
    berth: NotRequired[phase_reservation.PhaseHandoff | Literal["no phase reservations"]]


class ProfileRecoveryExtension(Protocol):
    def __call__(self, launch: ProfileSwitchLaunch) -> tuple[str, worker_admission.DispatchRecord]: ...


def _director_switch_work(launch: ProfileSwitchLaunch) -> tuple[str, worker_admission.DispatchRecord]:
    run = launch.member.run
    return (str(run.path) if isinstance(run, staff.OpenRun) else "",
            worker_admission.DispatchRecord("", worker_admission.SwitchState.NO_RECORD))


def _worker_switch_work(launch: ProfileSwitchLaunch) -> tuple[str, worker_admission.DispatchRecord]:
    admission = launch.admission
    if not isinstance(admission, worker_admission.WorkerStartAllowed):
        raise ValueError("the worker switch has no saved run")
    return str(admission.run), worker_admission.dispatch_record(admission.run, launch.member.name)


_PROFILE_RECOVERY_EXTENSIONS: dict[staff.Kind, ProfileRecoveryExtension] = {
    "worker": _worker_switch_work,
    "unit": _director_switch_work,
    "showrunner": _director_switch_work,
    "producer": _director_switch_work,
}


def export_profile_work(launch: ProfileSwitchLaunch) -> ProfileWorkState:
    """Keep the role's run and work receipts alongside its switch claim."""
    member = launch.member
    run, dispatch = _PROFILE_RECOVERY_EXTENSIONS[base_kind(member.kind)](launch)
    return ProfileWorkState(run=run, dispatch_id=dispatch.assignment_id, dispatch_state=dispatch.state.value,
                            accepted_messages=sorted(member.delivery_receipts), pending_messages=sorted(member.pending_deliveries),
                            restart_held=member.id in shutdown_record.read())


def restore_profile_work(launch: ProfileSwitchLaunch, source: staff.StaffRow, published: staff.StaffRow,
                         state: ProfileWorkState) -> None:
    """Verify that the new owner has the saved role, run and accepted work."""
    live = source.kind in staff.LIVE_SWITCH_KINDS
    if live:
        # A live member can pause or open a run during its switch.
        source = replace(source, run=published.run, paused=published.paused)
    if (published.id, published.kind, published.parent, published.role, published.worktree, published.run, published.paused) != (
            source.id, source.kind, source.parent, source.role, source.worktree, source.run, source.paused):
        raise ValueError("the destination did not retain the source role state")
    run, dispatch = _PROFILE_RECOVERY_EXTENSIONS[base_kind(source.kind)](launch)
    if not live and run != state["run"] or state["dispatch_id"] and state["dispatch_id"] != dispatch.assignment_id:
        raise ValueError("the destination did not retain the saved dispatch")
    if not set(state["accepted_messages"]).issubset(published.delivery_receipts):
        raise ValueError("the destination did not retain the message receipts")
    if not set(state["pending_messages"]).issubset(published.pending_deliveries.keys() | published.delivery_receipts.keys()):
        raise ValueError("the destination did not retain the pending messages")
    phases = tuple(worker_admission.SwitchState)
    if phases.index(dispatch.state) < phases.index(worker_admission.SwitchState(state["dispatch_state"])):
        raise ValueError("the destination dispatch state went backwards")
    if state["restart_held"] and published.id not in shutdown_record.read():
        shutdown_record.update(started=[], pending=[published.id])


def profile_session_id(operation: str, member: staff.StaffId, *, resume_source: bool) -> UUID:
    """Make the session ID that this switch gives to a new Claude conversation."""
    # A repeat of the switch must give the same ID. The staff record keeps UUID version 5 for fixtures.
    source = uuid5(NAMESPACE_URL, f"account-profile-switch:{operation}:{member}:{resume_source}")
    return UUID(bytes=source.bytes, version=4)


def source_code_mode(row: staff.StaffRow) -> staff.CodeMode | staff.NoCodeMode:
    """Read the mark, then the running process, then the saved launch of a stopped Claude session."""
    if isinstance(row.code_mode, staff.CodeMode) or models_registry.member_family(row) == "codex":
        return row.code_mode
    session = str(row.current_session)
    observed = herdr.read_conversation(session, "claude")
    if isinstance(observed, herdr.LiveConversation) and observed.pids:
        return code_mode.live_mode(row, pane_reader.native_process(observed.pids[0], "claude").environment)
    publication = pane_record.publication_for_session(session, record=staff.StaffSnapshot((row,)))
    return code_mode.resume_mode(row, session, publication.entry["environment"] if publication is not None else {})


def destination_code_mode(row: staff.StaffRow, source: staff.CodeMode | staff.NoCodeMode | staff.UnchangedCodeMode
                          ) -> staff.CodeMode | staff.NoCodeMode | staff.UnchangedCodeMode:
    """Use the setting of the role for a new conversation. Another member keeps the mode of its source."""
    return mode if isinstance(mode := code_mode.role_mode(row), staff.CodeMode) else source


def _claude_switch_launch(row: staff.StaffRow, role: registry_rows.RoleKind, record: staff.StaffSnapshot,
                          settings: models_registry.LaunchSettings,
                          configuration: models_registry.LaunchModelConfiguration, home: Path,
                          mode: staff.CodeMode | staff.NoCodeMode) -> tuple[dict[str, str], list[str]]:
    """Build the Claude launch of a director in the selected mode."""
    environment = code_mode.launch_environment(mode, named_account_environment(home))
    if role == "producer":
        return environment, producer_arguments(row.name, settings, configuration, mode=mode)
    environment["ENABLE_TOOL_SEARCH"] = "true"
    return environment, [*code_mode.launch_form(mode, row.name, remote_control=True), "--model", settings.model,
                         *(["--effort", settings.effort] if settings.effort else []),
                         *models_registry.compact_window_arguments(role, member=row, record=record, configuration=configuration),
                         "--settings", '{"disableAgentView": true}']


def _other_machine_refusal(row: staff.StaffRow, settings: models_registry.LaunchSettings, label: str, machine: str) -> str:
    """Name the machine of the session and the command to run there."""
    role = row.role.shown if isinstance(row.role, staff.KnownWorkerRole) else base_kind(row.kind)
    command = shlex.join(["set-model", role, settings.model, *([settings.effort] if settings.effort else []),
                          "--member", row.id, "--account", label])
    return f"{row.name}: its session runs on {machine}. On {machine}, run `agents {command}`."


def prepare_profile_switch(row: staff.StaffRow, record: staff.StaffSnapshot,
                           settings: models_registry.LaunchSettings, label: str, operation: str, *,
                           resume_source: bool = False, started: bool = False,
                           configuration: models_registry.LaunchModelConfiguration | None = None,
                           mode: staff.CodeMode | staff.NoCodeMode | staff.UnchangedCodeMode =
                           staff.UnchangedCodeMode.CURRENT) -> ProfileSwitchLaunch:
    """Check the enrolled role, launch host and account before changing its owner.

    A destination that already started needs no capacity check."""
    from scripts.agents import remote
    from scripts.herdr import worker_panes

    role = base_kind(row.kind)
    if role == "session":
        raise ValueError("a profile switch needs a producer, a showrunner, a unit director or a worker")
    if isinstance(row.job_binding, staff.DocumentJobBinding):
        raise ValueError(f"{row.name}: a document job keeps its launch profile. To change future jobs, run "
                         + f"`agents set-model {row.job_binding.role} <model> <effort>`.")
    machine, directory = shutdown_record.launch_folder(row, record)
    if machine != remote.local_machine():
        raise ValueError(_other_machine_refusal(row, settings, label, machine))
    account: accounts.AccountSelection
    if resume_source:
        if not isinstance(row.home, staff.SessionHome):
            raise ValueError("the original account is unproved")
        account = (accounts.CodexWorkersAccount(label, row.home.path) if settings.kind == "codex"
                   else accounts.NamedAccount(label, row.home.path))
    else:
        account = accounts.check_profile_switch_account(settings.kind, label, completed=started)
    if configuration is None:
        configuration = models_registry.current_launch_snapshot()
    admission: worker_admission.WorkerStartAllowed | DirectorSwitchAdmission = DirectorSwitchAdmission()
    identity = str(row.current_session) if resume_source else ""
    removed, agent_name = herdr.NO_ENVIRONMENT_REMOVALS, ""
    if role == "worker":
        admission = worker_admission.admit_switch_worker(row, worker_panes.worker_run(row, record=record))
        checked = worker_panes.checked_role_policy(
            worker_panes.dispatch_role(row), settings.kind, configuration=configuration, member=row)
        if isinstance(checked, worker_panes.StartRefused):
            raise ValueError(checked.detail)
        policy = worker_panes.owner_policy(record.parent_of(row), replace(checked.launch, settings=settings))
        prepared = worker_panes.launch_environment(policy, account, resume_source)
        if isinstance(prepared, worker_panes.StartRefused):
            raise ValueError(prepared.detail)
        variables = worker_panes.switch_variables(row, record, admission.run)
        environment, removed, agent_name = {**prepared, **variables.values}, variables.removed, variables.agent_name
        arguments = worker_panes.launch_arguments(policy, identity, directory)
    else:
        home = account.dir if isinstance(account, accounts.NamedAccount) else account.home
        if settings.kind == "codex":
            command = member_launch.codex_command(operation="resume" if resume_source else "start", identity=identity,
                                                  settings=settings, codex_home=home, trust_folder=directory)
            environment, arguments = command.environment, command.arguments
        else:
            selected = row.code_mode if isinstance(mode, staff.UnchangedCodeMode) else mode
            environment, arguments = _claude_switch_launch(row, role, record, settings, configuration, home, selected)
            if resume_source:
                arguments = ["--resume", identity, *arguments]
    operation_member = profile_session_id(operation, row.id, resume_source=resume_source)
    if settings.kind == "claude" and not resume_source:
        arguments = ["--session-id", str(operation_member), *arguments]
    environment = configuration.environment(environment)
    return ProfileSwitchLaunch(row, settings, account, directory, herdr.row_workspace(row, record, row.name),
                               f"{row.name} profile {operation_member.hex[:12]}", environment, tuple(arguments), admission,
                               removed=removed, agent_name=agent_name)


def retain_profile_berth(launch: ProfileSwitchLaunch, handoff: phase_reservation.PhaseHandoff) -> ProfileSwitchLaunch:
    """Keep the native launch identity separate from its saved Berth key."""
    berth = phase_reservation.berth_handoff_environment(handoff)
    return replace(launch, environment={**launch.environment, **berth}, removed=launch.removed - berth.keys())


def profile_switch_pane(launch: ProfileSwitchLaunch, client: herdr.Herdr) -> str:
    """Open a pane for this operation."""
    return herdr.open_tab(client.session, launch.workspace, launch.title, str(launch.directory), launch.environment)


def open_profile_switch_pane(launch: ProfileSwitchLaunch, client: herdr.Herdr,
                             source: ProfileSwitchPane | NoSourcePane) -> ProfileSwitchPane:
    """Open the destination pane. A worker keeps its place beside its director."""
    if base_kind(launch.member.kind) == "worker":
        from scripts.agents import worker_switch
        from scripts.herdr import worker_panes

        if isinstance(source, ProfileSwitchPane) and source.session == client.session:
            split = worker_switch.source_split(client, source.pane, source.terminal)
            if isinstance(split, herdr.ExistingPane):
                return source
        opened = worker_panes.open_switch_split(launch.member, client, launch.directory, launch.environment, launch.title)
        if isinstance(opened, herdr.ExistingPane):
            return ProfileSwitchPane(client.session, opened.pane, opened.terminal)
    pane = profile_switch_pane(launch, client)
    return ProfileSwitchPane(client.session, pane, client.command_terminal(pane))


def find_open_profile_switch_pane(client: herdr.Herdr, title: str) -> ProfileSwitchPane | None:
    """Find the shell that opened for this saved reservation."""
    matches = [row for row in client.panes() if row.get("label") == title]
    if not matches:
        return None
    if len(matches) != 1:
        raise ValueError("the switch reservation matches more than one pane")
    row = matches[0]
    pane = row["pane_id"]
    if not (terminal := row.get("terminal_id")):
        raise ValueError("the switch reservation has no terminal")
    if row["session_id"] is not None or not isinstance(client.pane_activity(pane), herdr.PaneAtShell):
        raise ValueError("the switch reservation does not have an empty shell")
    return ProfileSwitchPane(client.session, pane, terminal)


def verify_unstarted_profile_pane(client: herdr.Herdr, pane: str, terminal: str) -> None:
    """Check that an old reservation can roll back without a destination stop."""
    if not pane:
        return
    row = client.pane_row(pane)
    if isinstance(row, pane_reader.NoPane):
        return
    if row["session_id"] is not None or not herdr.check_target(
            "", action="close", place=herdr.HerdrPlace(client.session, pane), terminal=terminal, pane_info=row, client=client):
        raise ValueError("the old switch reservation has no proof of an empty shell")


def process_account_home(environment: Mapping[str, str], variable: str, kind: str) -> Path:
    directory = environment.get(variable)
    home = Path(directory) if directory else Path(environment.get("HOME", "")) / f".{kind}"
    if not home.is_absolute():
        raise ValueError(f"the selected pane's {kind.title()} account is unresolved")
    return home


def claude_pane_profile(client: herdr.Herdr, pane: str, terminal: str, identity: str) -> session_footer.ScreenModel:
    return session_footer.current_claude_model(client.command_footer(pane, terminal, target=identity, codex=False))


def verify_live_pane_profile(client: herdr.Herdr, pane: str, identity: str,
                             settings: models_registry.LaunchSettings, *, terminal: str = "",
                             owner_kind: staff.Kind | None = None) -> None:
    """Check the current model and effort of the verified pane."""
    terminal = terminal or client.command_terminal(pane)
    process = client.native_pane_process(pane, settings.kind, operation_deadline.remaining(pane_reader.PROGRAM_TIMEOUT_SECONDS))
    if process.current_identity != identity:
        raise herdr_types.HerdrFailure(f"{pane}: the conversation changed", "wrong_target")
    if settings.kind == "claude":
        home = process_account_home(process.environment, "CLAUDE_CONFIG_DIR", "claude")
        wanted = claude_account_version(settings.model, home)
        visible = (claude_pane_profile(client, pane, terminal, identity),)
    else:
        home = process_account_home(process.environment, "CODEX_HOME", "codex")
        footer = client.command_footer(pane, terminal, target=identity, codex=True, owner_kind=owner_kind)
        wanted = settings.model
        visible = accounts.codex_pane_models(client, pane, terminal, identity, home, footer, retry_rollout=True,
                                             owner_kind=owner_kind)
    if not any(current.model == wanted and (not settings.effort or current.effort == settings.effort)
               for current in visible):
        raise ValueError(f"{pane}: the live profile does not match {settings.model}:{settings.effort or 'native effort'}")


def claude_account_version(model: str, home: Path) -> str:
    """Return the model version in the format of the Claude footer."""
    return session_footer.claude_model_key(claude_account_model(model, home, pane_reader.PROGRAM_TIMEOUT_SECONDS))


def claude_account_model(model: str, home: Path, timeout: float) -> str:
    environment = {**os.environ, models_registry.OPERATION_ENVIRONMENT[0]: "", "CLAUDE_CONFIG_DIR": str(home)}
    selected = models_registry.claude_model(model, environment, timeout=timeout)
    operation_deadline.check()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", selected) or not re.fullmatch(session_footer.CLAUDE_MODEL, selected):
        raise ValueError(f"could not resolve {model} to one Claude model version")
    return selected


def _profile_call_allowance(timeout: float, began: float) -> float:
    """Measure the time available to Herdr even if the outer deadline has passed."""
    return min(timeout, max(0.0, worker_lifecycle.effective_deadline() - began))


def start_profile_destination(launch: ProfileSwitchLaunch, pane: str, client: herdr.Herdr, *,
                              started_at: datetime) -> ProvedSwitchDestination:
    """Bind a new launch or verify the native ID saved for this pane."""
    from scripts.agents import remote
    from scripts.herdr import worker_panes

    start = launch.start
    if isinstance(start, UnreservedProfileStart) or start.pane.pane != pane:
        raise ValueError("the launch pane does not match the saved switch")
    start.pane.verify(client)
    arguments = launch.arguments
    marker = ""
    if isinstance(start, NewProfileDestination) and launch.settings.kind == "codex":
        # An unselected profile records the launch in argv without changing the active profile.
        marker = f"profiles.profile_switch_{start.marker}.model={json.dumps(launch.settings.model)}"
        arguments = ("-c", marker, *arguments)
    if isinstance(client.pane_activity(pane), herdr.PaneAtShell):
        environment = herdr.prepare_session_environment("", str(launch.directory), launch.environment,
                                                          launch.removed)
        if isinstance(environment, nix_env.Refused):
            raise ValueError(str(environment))
        if isinstance(start, SavedProfileDestination):
            arguments = resume_proved_profile_destination(launch, start.native).arguments
        configured = member_launch.ConfiguredLaunch(accounts.numbered_account_label(launch.account.label, launch.settings.kind),
            member_launch.ModelId(launch.settings.model), member_launch.Effort(launch.settings.effort), launch.home.path)
        start.pane.verify(client)
        if isinstance(start, (SavedProfileDestination, ProfileSourceRecovery)):
            current = staff.authority_snapshot()
            if staff.switch_native_conflicts(current.all_rows, launch.member.id, start.native):
                raise ValueError(f"{start.native}: the native conversation belongs to another member")
        code_mode.ensure_launch(launch.environment)
        timeout = conf.read("shutdown").number("start_seconds")
        limit = limit_stops.ConfigLimit("shutdown", "start_seconds")
        work = f"Profile move of {launch.member.name} has no confirmed start"
        began = time.monotonic()
        allowed = _profile_call_allowance(timeout, began)
        try:
            started = herdr.launch_prepared_agent(client.session, herdr.ProfileSwitchPaneLaunch(pane, start.pane.terminal),
                environment, launch.settings.kind, list(arguments), herdr.NoOpeningPrompt(), int(timeout * 1000),
                agent=launch.member.id, client=client,
                agent_name=launch.agent_name or herdr.AgentNameSource.MEMBER_REFERENCE, configured=configured)
        except Exception:
            limit_stops.record_spent(limit, timeout, allowed, time.monotonic() - began, work)
            raise
        if (not isinstance(started.outcome, (herdr.PromptSubmissionNotRequired, herdr.ClaudeTrustNotWritten))
                and started.outcome.state != "confirmed"):
            limit_stops.record_spent(limit, timeout, allowed, time.monotonic() - began, work)
        if isinstance(started.outcome, herdr.AgentNotStarted) and isinstance(client.pane_activity(pane), herdr.PaneAtShell):
            raise ProfileDestinationNotStarted(started.outcome.reason)
        if isinstance(started.outcome, herdr.PromptNotSubmitted):
            raise ValueError(started.outcome.reason)
        if started.pane != pane:
            raise ValueError("the launch pane does not match the saved switch")
    if isinstance(start, NewProfileDestination) and launch.settings.kind == "codex":
        # A fresh Codex reports its native ID only at its first turn.
        start.pane.verify(client)
        _ = worker_panes.codex_start_session(client, pane)
    expected = "" if isinstance(start, NewProfileDestination) else start.native
    native = start.pane.observe(client, launch.settings.kind, native=expected)
    identity = staff.native_id(native.process.current_identity)
    if isinstance(start, NewProfileDestination):
        if launch.settings.kind == "codex":
            options = iter(native.arguments[1:])
            proved = any(option == "-c" and value == marker for option, value in
                         (pane_reader.codex_option(arg, options) for arg in options))
        else:
            proved = identity == start.marker and ("--session-id", start.marker) in zip(native.arguments, native.arguments[1:])
        if not proved:
            raise ValueError("the destination process does not match this switch launch")
        start.record_start(identity)
    try:
        pane_record.verify_native_profile(launch.settings, native.arguments, native.process.environment, launch.home.path)
        if _switch_permissions(native.arguments) != _switch_permissions(launch.arguments):
            raise ValueError("the destination has different role permissions")
        verify_live_pane_profile(client, pane, identity, launch.settings, terminal=start.pane.terminal,
                                 owner_kind=launch.member.kind)
    except ValueError as error:
        raise ProfileDestinationRejected(identity, str(error)) from error
    return ProvedSwitchDestination(identity, pane,
                                   staff.NativeOwnerStart(launch.settings.kind, remote.local_machine(), started_at))


def _switch_permissions(arguments: Iterable[str]) -> dict[str, str]:
    values = {"-s": "--sandbox", "-a": "--ask-for-approval", "--sandbox": "--sandbox",
              "--ask-for-approval": "--ask-for-approval", "--permission-mode": "--permission-mode",
              "--tools": "--tools", "--allowedTools": "--allowedTools", "--allowed-tools": "--allowedTools",
              "--disallowedTools": "--disallowedTools", "--disallowed-tools": "--disallowedTools",
              "--mcp-config": "--mcp-config", "--add-dir": "--add-dir", "--plugin-dir": "--plugin-dir"}
    switches = {"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--full-auto",
                "--dangerously-bypass-approvals-and-sandbox", "--yolo", "--strict-mcp-config"}
    permissions: dict[str, str] = {}
    remaining = iter(arguments)
    for argument in remaining:
        flag, separator, value = argument.partition("=")
        if flag == "--":
            break
        if flag in values:
            key = values[flag]
            option = value if separator else next(remaining, "")
            permissions[key] = permissions[key] + "\n" + option if key in permissions else option
        elif flag in switches:
            permissions[flag] = ""
        elif flag in ("-c", "--config"):
            key, _, setting = (value if separator else next(remaining, "")).partition("=")
            if key.strip() in ("sandbox_mode", "approval_policy", "sandbox_workspace_write"):
                permissions[key.strip()] = setting.strip()
    return permissions


def resume_proved_profile_destination(launch: ProfileSwitchLaunch, identity: str) -> ProfileSwitchLaunch:
    """Resume the known destination instead of starting another conversation."""
    if launch.settings.kind == "codex":
        arguments = launch.arguments[2:] if launch.arguments[:1] == ("resume",) else launch.arguments
        return replace(launch, arguments=("resume", identity, *arguments))
    flag = "--session-id" if "--session-id" in launch.arguments else "--resume"
    index = launch.arguments.index(flag)
    return replace(launch, arguments=("--resume", identity, *launch.arguments[:index], *launch.arguments[index + 2:]))


def _record_profile_prompt_stop(row: staff.StaffRow, timeout: float, allowed: float, began: float) -> None:
    limit_stops.record_spent(limit_stops.ConfigLimit("shutdown", "start_seconds"), timeout, allowed,
                             time.monotonic() - began, f"Profile move of {row.name} has no confirmed prompt")


def _codex_profile_prompt(client: herdr.Herdr, pane: ProfileSwitchPane, row: staff.StaffRow, home: Path, text: str,
                           timeout: float) -> herdr.PromptSubmitOutcome:
    prompt = script_prompt(text)

    def received() -> bool:
        try:
            path = worker_admission.codex_transcript_source(row.current_session, home)
        except ValueError:
            return False
        return any(isinstance(entry, str) and entry.startswith("user:\n") and entry.removeprefix("user:\n").strip() == prompt
                   for entry in worker_admission.transcript_entries(path, set()))

    if not received():
        began = time.monotonic()
        allowed = operation_deadline.remaining(timeout)
        deadline = began + allowed
        with operation_deadline.within(deadline):
            pane.verify(client)
            try:
                client.prompt(pane.pane, prompt, target=row.current_session)
            except Exception:
                _record_profile_prompt_stop(row, timeout, allowed, began)
                raise
        while not received():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _record_profile_prompt_stop(row, timeout, allowed, began)
                return herdr.PromptNotSubmitted("no Codex user turn confirms the continuation")
            time.sleep(min(herdr.PANE_POLL_SECONDS, remaining))
    return herdr.PromptSubmitted(datetime.now(timezone.utc))


def resume_profile_work(launch: ProfileSwitchLaunch, published: staff.StaffRow, pane: str, source: staff.StaffRow,
                        source_family: staff.NativeFamily, operation: str, since: datetime,
                        client: herdr.Herdr) -> herdr.PromptSubmitOutcome:
    """Give the destination the source reference and seek a work receipt."""
    from scripts.agents import worker_switch

    history = timers = ""
    if published.current_session != source.current_session:
        root = Path(__file__).resolve().parents[2]
        prefix = "codex" if source_family == "codex" else "session"
        read_history = shlex.join([str(root / "scripts/lib/py"), str(root / "scripts/agents/catch_up.py"),
                                   f"{prefix}:{source.current_session}", "--since-compaction"])
        file = f"profile-switch-{operation}.txt"
        folder = session_folder.launch_folder(session_folder.member_for(published, staff.local_snapshot()),
                                              published.current_session)
        output = f"{file} in your session folder"
        if folder is not None:
            with suppress(OSError):
                output = str(session_folder.make_temp_folder(folder) / file)
        history = (f"Run `{read_history}` and save its output to {output}.\n"
                   "Read the file in parts with offset and limit. Read one tool result at a time.\n")
        timers = ("If the source transcript is missing, continue with the saved work.\n"
                  "Timers and background shell tasks of the old session did not move. "
                  "Find them in the old conversation, and start again each one that you still need.\n")
    work = export_profile_work(replace(launch, member=published))
    command = ""
    if base_kind(published.kind) == "unit":
        unit = command_for_family(staff.unit_command(published), launch.settings.kind)
        command = f"Resume the unit with {unit}."
    elif base_kind(published.kind) == "showrunner" and isinstance(published.doc, staff.LiveDoc):
        produce = command_for_family("/showrunner:produce", launch.settings.kind)
        command = f"Resume the production with {produce} {published.doc.path} resume."
    elif base_kind(published.kind) == "producer":
        produce = command_for_family("/producer:produce", launch.settings.kind)
        command = f"Resume the producer with {produce}."
    ending = "Use the saved dispatch and message IDs. Continue the last unfinished authorized work."
    task: worker_switch.OpenWorkerTask | worker_switch.NoOpenWorkerTask = worker_switch.NoOpenWorkerTask.CURRENT
    if base_kind(published.kind) == "worker":
        task = worker_switch.open_task(published, Path(work["run"]), staff.authority_snapshot())
        if isinstance(task, worker_switch.OpenWorkerTask):
            worker_switch.bind_task(published, task, launch.settings, source_family)
        prompt = worker_switch.task_prompt(published, task, source)
        if isinstance(prompt, worker_switch.TaskPrompt):
            command, ending = prompt.command, prompt.ending
        elif not isinstance(published.paused, staff.Paused):
            worker_switch.confirm_task(published, task)
            return herdr.PromptSubmitted(datetime.now(timezone.utc))
    run = f"Use the saved run at {work['run']}.\n" if work["run"] else ""
    text = (
        f"Profile move {operation}.\n{history}{timers}" +
        f"{command}\n{run}Check build, push and acceptance receipts before issuing work.\n" +
        ending)
    if isinstance(published.paused, staff.Paused):
        text = f"Profile move {operation}.\n{history}{resume_message.paused_message(published.paused, launch.settings.kind)}"
    timeout = conf.read("shutdown").number("start_seconds")
    if isinstance(launch.start, UnreservedProfileStart) or launch.start.pane.pane != pane:
        raise ValueError("the continuation pane does not match the saved switch")
    saved_pane = launch.start.pane
    if launch.settings.kind == "codex":
        outcome = _codex_profile_prompt(client, saved_pane, published, launch.home.path, text, timeout)
    else:
        opening = herdr.OpeningPrompt(text, herdr.SessionTranscript(launch.home.path, published.current_session))
        saved_pane.verify(client)
        began = time.monotonic()
        allowed = _profile_call_allowance(timeout, began)
        try:
            outcome = client.submit_opening_prompt(pane, opening, since, int(timeout * 1000))
        except Exception:
            _record_profile_prompt_stop(published, timeout, allowed, began)
            raise
        if isinstance(outcome, herdr.PromptNotSubmitted):
            _record_profile_prompt_stop(published, timeout, allowed, began)
    if not isinstance(outcome, herdr.PromptNotSubmitted) and not isinstance(published.paused, staff.Paused):
        worker_switch.confirm_task(published, task)
    return outcome


class AllRestartRows(Enum):
    CURRENT = "all staff rows"


@dataclass(frozen=True)
class SelectedRestartRows:
    """Observe only the requested fixed staff rows."""

    ids: frozenset[staff.StaffId]


class WorkerRestartScope(Enum):
    FOLLOW_OWNER = "restore the owner's workers"
    SELECTED_ROWS = "restart only selected rows"


class LiveWorkerRecovery(Enum):
    LEAVE_RUNNING = "leave a live worker unchanged"
    RESTORE_BEFORE_REMOVAL = "restore the worker before removing its restart entry"


class RestartDisposition(Enum):
    STARTED = "this attempt launched the row"
    RESTORED = "the row needs no new launch"
    DID_NOT_STOP = "the original session still runs"
    HELD = "the row stays stopped"
    REMOVED = "the row no longer exists, so its id left the restart record"


class RestartSuccessReport(Enum):
    START_ROW = "start_row prints the success line"
    CALLER = "the caller prints the success line"


class RegularRestart(Enum):
    CURRENT = "start after the regular stop pass"


@dataclass(frozen=True)
class IdleAgentRestart:
    source: herdr.IdleRestartSource
    destination: herdr.ScopedRestartPane
    foreground: herdr.ForegroundLaunch
    operation: shutdown_record.RestartActivity

    def stop(self, member: staff.StaffId) -> None:
        operation_deadline.check()
        previous = str(member) in shutdown_record.read()
        shutdown_record.update(started=[], pending=[member])
        result = stop_resume.stop(self.source.identity, self.source.kind, idle_restart=self.source)
        if isinstance(result, IdleRestartBusy):
            if not previous:
                shutdown_record.remove_started([member])
            raise herdr.IdleRestartBecameBusy(result.reason)
        if not isinstance(result, Stopped):
            raise OSError(result.reason if isinstance(result, StopFailed) else "The source exited before the stop")
        self.operation.claim_rows([member])


class PendingTakeoverMode(Enum):
    STANDARD = "use the normal restart and worker restore rules"
    ACCOUNT_MOVE = "report the director and worker restore results separately"
    LIVE_REPLACEMENT_ONLY = "keep the source stopped and use only a live replacement"


SAME_PANE_CONTINUATION_REFUSAL = "Resume the director from another pane to deliver its continuation."


@dataclass(frozen=True)
class FailedHolderStart:
    """A failed start retains its arguments for one stopped-director retry."""

    holder: staff.StaffRow
    focus: bool
    error: Exception


class ResumeCheckState(Enum):
    NO_MESSAGE = "no continuation message"
    NO_WORK = "no work after the continuation message"
    UNREADABLE = "transcript unreadable"
    RESUMED = "resumed"


@dataclass
class CodexResumeTranscript:
    """Read new turns in the account and thread used at launch."""

    transcript: herdr.SessionTranscript
    since: datetime
    offsets: dict[Path, int] = field(default_factory=dict)

    def skip_existing_turns(self) -> None:
        try:
            source = worker_admission.codex_transcript_source(self.transcript.session_id, self.transcript.config_dir)
            with open_transcript(source) as stream:
                self.offsets[source] = herdr.complete_transcript_offset(stream)
        except (OSError, ValueError):
            pass

    def progress(self, text: str) -> ResumeCheckState:
        state = ResumeCheckState.NO_MESSAGE
        try:
            source = worker_admission.codex_transcript_source(self.transcript.session_id, self.transcript.config_dir)
            offset = self.offsets.get(source, 0)
            if source.stat().st_size < offset:
                offset = 0
            for row in worker_admission.transcript_records(
                    source, offset=offset, boundary=worker_admission.TranscriptRecordBoundary.COMPLETE_LINES):
                if isinstance(row, worker_admission.TornTranscriptRecord):
                    return ResumeCheckState.UNREADABLE
                stamp = row.get("timestamp")
                if not isinstance(stamp, str):
                    continue
                at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if at.tzinfo is None or at <= self.since:
                    continue
                entry = worker_admission.transcript_entry(row, set())
                if entry.startswith("user:\n") and text in entry:
                    state = ResumeCheckState.NO_WORK
                elif state is ResumeCheckState.NO_WORK:
                    raw = row.get("payload")
                    if isinstance(raw, dict):
                        payload = cast(dict[str, object], raw)
                        if (payload.get("role") == "assistant"
                                or payload.get("type") in ("agent_message", "function_call", "custom_tool_call")):
                            return ResumeCheckState.RESUMED
            return state
        except (OSError, ValueError, UnicodeError, subprocess.SubprocessError):
            return ResumeCheckState.UNREADABLE


@dataclass
class DirectorResumeCheck:
    name: str
    text: str
    reader: herdr.TranscriptCursor | CodexResumeTranscript
    staff_id: str = ""

    def progress(self) -> ResumeCheckState:
        if isinstance(self.reader, CodexResumeTranscript):
            return self.reader.progress(self.text)
        turns = self.reader.read_turns()
        if isinstance(self.reader.readability, herdr.TranscriptUnreadable) or not self.reader.current_paths:
            return ResumeCheckState.UNREADABLE
        state = ResumeCheckState.NO_MESSAGE
        for turn in sorted(turns, key=lambda turn: turn[0]):
            row = turn[1]
            if state is ResumeCheckState.NO_WORK and row.get("type") == "assistant":
                return ResumeCheckState.RESUMED
            if (row.get("type") == "user" and not row.get("isMeta", False)
                    and herdr.prompt_matches(self.text, herdr.turn_text(row))):
                state = ResumeCheckState.NO_WORK
        return state


class NoDirectorResumeChecks(Enum):
    CURRENT = "this caller does not check director progress"


class RetainedPaneState(Enum):
    SHELL = "the retained pane has no native agent"
    EXITING = "the retained pane still has work or unknown evidence"
    ABSENT = "the retained pane is absent"
    FOREIGN = "another terminal or native owner holds the pane"


@dataclass(frozen=True)
class RetainedRestartPane:
    """The original terminal and publication owned by the restarted row."""

    row: staff.StaffRow
    publication: pane_launch.LaunchPublication
    client: herdr.Herdr
    terminal: str

    def state(self) -> RetainedPaneState:
        try:
            pane = next((pane for pane in self.client.panes()
                         if pane["pane_id"] == self.publication.entry["pane_id"]), None)
            if pane is None:
                return RetainedPaneState.ABSENT
            if not self.terminal or pane.get("terminal_id") != self.terminal:
                return RetainedPaneState.FOREIGN
            identities = pane_launch.native_sessions(self.client, pane)
            if identities - {str(self.row.current_session)}:
                return RetainedPaneState.FOREIGN
            if not identities and isinstance(self.client.pane_activity(pane["pane_id"]), herdr.PaneAtShell):
                return RetainedPaneState.SHELL
        except (OSError, ValueError, herdr_types.HerdrFailure):
            pass
        return RetainedPaneState.EXITING


@dataclass(frozen=True)
class ReplacedRestartPane:
    """A retained source whose replacement started before its terminal became idle."""

    source: RetainedRestartPane
    destination_client: herdr.Herdr
    destination: Path
    attempt: pane_launch.ResumeAttempt
    proof: pane_launch.VerifiedResume
    keep_destination: bool = False

    def finish(self) -> bool:
        state = self.source.state()
        if state is RetainedPaneState.FOREIGN:
            return True
        if state is RetainedPaneState.EXITING:
            return False
        try:
            pane_launch.finish_restore(self.source.publication.path, self.source.publication.entry,
                self.attempt, self.proof,
                close=(lambda _pane: False) if self.keep_destination else self.destination_client.close_tab_confirmed,
                destination=self.destination,
                close_source=lambda pane: self.source.client.close_tab_confirmed(pane, terminal=self.source.terminal),
                source_pane=pane_launch.ResumeSourcePane(self.source.publication.entry["pane_id"]))
            return pane_launch.read_strict(self.source.publication.path).get(
                self.source.publication.entry["pane_id"]) != self.source.publication.entry
        except (OSError, ValueError, herdr_types.HerdrFailure):
            return False


class WorkerRestoreIncomplete(OSError):
    """Keep the relevant rows in the restart record."""


class RestartReadinessUnconfirmed(OSError):
    """The launch retains its process or its opening prompt receipt."""


@dataclass(frozen=True)
class FollowUp:
    name: str
    reason: str
    step: str
    unit: str = ""
    operator: bool = False
    director_check: bool = False
    worker_inspection: bool = False

    def line(self) -> str:
        reason = " ".join(self.reason.split()).rstrip(".")
        return f"{self.name}: {reason}. {self.step}".rstrip()


class FollowUpFields(TypedDict):
    name: str
    reason: str
    step: str
    unit: str
    operator: bool
    director_check: bool
    worker_inspection: NotRequired[bool]


class DetachedReport(TypedDict):
    retry: str
    targets: dict[str, str]
    units: dict[str, str]
    issues: dict[str, FollowUpFields]
    stop_ids: NotRequired[list[str]]
    saved_ids: NotRequired[list[str]]


@dataclass(frozen=True)
class DetachedRestartPlan:
    stop_ids: frozenset[staff.StaffId]
    saved_ids: tuple[staff.StaffId, ...]


class RestartPlanSource(Enum):
    DISCOVER = "discover the stop and restore rows"


class NamedSessionState(Enum):
    LOCAL = "runs here"
    STOPPED = "does not run"
    REMOTE = "on another computer"
    EXCLUDED = "outside the selected account"
    UNKNOWN = "cannot read the session state"
    MISSING = "no staff row"


class LogWriter(Enum):
    LOCAL = "this process owns the report"
    CHILD = "the child claimed the report"
    UNKNOWN = "this process could not check the claim"


@dataclass
class BulkReport:
    log: Path
    command: str
    retry: str
    targets: dict[str, str] = field(default_factory=dict)
    units: dict[str, str] = field(default_factory=dict)
    completed: set[str] = field(default_factory=set)
    issues: dict[str, FollowUp] = field(default_factory=dict)
    preview: list[str] = field(default_factory=list)
    inherited: set[str] = field(default_factory=set)
    fixed_targets: frozenset[str] | None = None
    writer: LogWriter = LogWriter.LOCAL
    log_stream: io.FileIO | None = None
    log_error: OSError | ValueError | None = None
    stop_plan_recorded: bool = False
    stop_signal: signal.Signals | None = None
    not_started: dict[str, str] = field(default_factory=dict)
    reboot: bool = False
    restart_plan: DetachedRestartPlan | RestartPlanSource = RestartPlanSource.DISCOVER
    rows: dict[str, staff.StaffRow] = field(default_factory=dict)
    row_status: dict[str, str] = field(default_factory=dict)
    named_restart: bool = False
    start_errors: dict[str, str] = field(default_factory=dict)
    discovery: dict[str, NamedSessionState] = field(default_factory=dict)
    stop_targets: dict[staff.StaffId, staff.SessionProcessGeneration] = field(default_factory=dict)
    timing: dict[str, list[tuple[str, float]]] = field(default_factory=dict)
    notice_keys: dict[str, str] = field(default_factory=dict)
    on_finish: Callable[[str, int, int], None] | None = None
    _progress_lock: Lock = field(default_factory=Lock, init=False, repr=False, compare=False)

    def track(self, row: staff.StaffRow, record: staff.StaffSnapshot) -> None:
        owner = record.parent_of(row) if base_kind(row.kind) == "worker" else row
        with self._progress_lock:
            self.rows[row.id] = row
            self.targets[row.id] = f"{owner.name} / {row.name}" if base_kind(row.kind) == "worker" and owner is not None else row.name
            if owner is not None and base_kind(owner.kind) in ("unit", "showrunner"):
                self.units[row.id] = owner.name

    @property
    def reports_restart(self) -> bool:
        return self.command == "agents restart" and not self.reboot

    def stopped_target(self, row: staff.StaffRow, record: staff.StaffSnapshot,
                       resolver: session_staff.RowResolver) -> None:
        from scripts.agents import remote

        try:
            machine, _folder = shutdown_record.launch_folder(row, record, resolver=resolver)
        except (OSError, ValueError) as error:
            self.named_target(row, NamedSessionState.STOPPED, _error_reason(error).removeprefix(f"{row.name}: "))
            return
        if machine != remote.local_machine():
            self.named_target(row, NamedSessionState.REMOTE, f"The session is on {machine}")
            return
        if isinstance(row.exited, staff.Exited):
            reason = "The session has an exit hold"
        elif isinstance(row.paused, staff.Paused):
            reason = "The session has a pause hold"
        else:
            reason = f"The session does not run. Run agents restart --only {row.id} to start it"
        self.named_target(row, NamedSessionState.STOPPED, reason)

    def named_target(self, row: staff.StaffRow, state: NamedSessionState, reason: str = "") -> None:
        self.discovery[row.id] = state
        if reason and row.id not in self.issues:
            self.targets[row.id] = row.name
            self.failure(row.id, row.name, reason)

    def exit_status(self, code: int) -> int:
        if self.named_restart and (self.start_errors or self.issues or self.targets.keys() - self.completed):
            return code or 1
        return code

    def step_time(self, key: str, step: str, began: float) -> None:
        self.record_time(key, step, time.monotonic() - began)

    def record_time(self, key: str, step: str, seconds: float) -> None:
        with self._progress_lock:
            self.timing.setdefault(key, []).append((step, seconds))

    def timing_lines(self) -> str:
        if not self.reports_restart:
            return ""
        return "".join(f"{self.targets.get(key, key)} ({key}): {step} {seconds:.3f} s\n"
                       for key in self.targets for step, seconds in self.timing.get(key, ()))

    def record_failure_notices(self, issues: Mapping[str, FollowUp]) -> None:
        for key, issue in issues.items():
            row = self.rows.get(key)
            if row is None or key in self.notice_keys or (key in self.completed and key not in self.issues):
                continue
            if key in self.row_status and key not in self.issues:
                continue
            try:
                self.notice_keys[key] = shutdown_failures.reserve_notice_key(row.current_session)
            except (OSError, ValueError) as error:
                self.issues[key] = replace(issue, reason=f"{issue.reason}. Could not save the notice key. {_error_reason(error)}")

    def failure(self, key: str, name: str, reason: str) -> None:
        step = "" if self.reports_restart else f"Nate runs {self.retry} again."
        self.issues[key] = FollowUp(self.targets.get(key, name), reason, step, operator=bool(step))

    def detached_row_failure(self, key: str, error: BaseException) -> None:
        status = "stopped" if self.command == "agents stop --all" else "back"
        reason = f"Could not confirm the session is {status}. {_error_reason(error)}"
        self.issues[key] = FollowUp(self.targets[key], reason, UNKNOWN_ERROR_STEP, operator=True)

    def log_repair_step(self) -> str:
        error = self.log_error
        path = shlex.quote(str(self.log.parent))
        cause = error.errno if isinstance(error, OSError) else None
        if cause == errno.EACCES:
            folder = self.log.parent
            with suppress(OSError):
                folder = next((parent for parent in self.log.parents if parent.is_dir()), folder)
            repair = f"gives this account write and search access to {shlex.quote(str(folder))}"
            return (f"Nate {repair}. Nate gives this account search access to the parent folders. "
                    f"Then Nate runs {self.retry} again.")
        elif cause == errno.ENOTDIR:
            blocked = None
            with suppress(OSError):
                blocked = next((parent for parent in self.log.parents if parent.is_file()), None)
            if blocked is None:
                return UNKNOWN_ERROR_STEP
            repair = f"moves the file at {shlex.quote(str(blocked))} and creates a writable folder at that path"
        elif cause == errno.ENOSPC:
            repair = f"frees space on the filesystem that contains {path}"
        else:
            return UNKNOWN_ERROR_STEP
        return f"Nate {repair}. Then Nate runs {self.retry} again."

    def finish(self, key: str) -> None:
        with self._progress_lock:
            first = key not in self.completed
            self.completed.add(key)
            _ = self.issues.pop(key, None)
            if first and self.on_finish is not None:
                self.on_finish(self.targets[key], len(self.completed), len(self.targets))

    def mark_not_started(self, keys: Iterable[str], retry: str) -> None:
        step = _plain_terminal_step(retry)
        for key in keys:
            _ = self.not_started.setdefault(key, step)

    def detach_data(self) -> str:
        issues: dict[str, FollowUpFields] = {key: {
            "name": issue.name, "reason": issue.reason, "step": issue.step,
            "unit": issue.unit, "operator": issue.operator, "director_check": issue.director_check,
            "worker_inspection": issue.worker_inspection,
        } for key, issue in self.issues.items()}
        data: DetachedReport = {
            "retry": self.retry,
            "targets": self.targets,
            "units": self.units,
            "issues": issues,
        }
        if isinstance(self.restart_plan, DetachedRestartPlan):
            data["stop_ids"] = sorted(self.restart_plan.stop_ids)
            data["saved_ids"] = list(self.restart_plan.saved_ids)
        return json.dumps(data)

    def receive(self, data: DetachedReport) -> None:
        self.targets.update(data["targets"])
        self.fixed_targets = frozenset(data["targets"])
        self.units.update(data["units"])
        self.issues.update({key: FollowUp(**issue) for key, issue in data["issues"].items()})
        self.inherited.update(self.issues)
        if "stop_ids" in data and "saved_ids" in data:
            self.restart_plan = DetachedRestartPlan(frozenset(map(staff.StaffId, data["stop_ids"])),
                tuple(map(staff.StaffId, data["saved_ids"])))

    def follow_ups(self, *, dry_run: bool = False, failure: FollowUp | None = None) -> dict[str, FollowUp]:
        status = "stopped" if self.command == "agents stop --all" else "back"
        targets = self.targets.keys() if self.fixed_targets is None else self.fixed_targets
        completed = targets & self.completed
        issues = dict(self.issues)
        for key in self.not_started.keys() - completed:
            earlier = issues.get(key)
            reason = "not started: the restart was stopped"
            if earlier is not None:
                reason = f"{reason}. {earlier.reason}"
            issues[key] = FollowUp(self.targets[key], reason, self.not_started[key], operator=True)
        missing = targets - completed - issues.keys() - self.row_status.keys()
        received = self.stop_signal
        if failure is not None and not missing and failure not in issues.values():
            issues["detached"] = failure
        if failure is not None or received is not None:
            for key in completed - issues.keys():
                issues[key] = FollowUp(self.targets[key], f"The session is {status}", "")
        command_issue = issues.get("") if self.fixed_targets is not None else None
        if not dry_run or failure is not None:
            for key in missing:
                cause = failure or command_issue
                reason = f"Could not confirm the session is {status}"
                if cause is not None:
                    reason = f"{reason}. {cause.reason}"
                step = cause.step if cause is not None else f"Nate runs {self.retry} again."
                issues[key] = FollowUp(self.targets[key], reason, step, operator=True)
        return issues

    def lines(self, *, dry_run: bool = False, failure: FollowUp | None = None) -> list[str]:
        status = "stopped" if self.command == "agents stop --all" else "back"
        targets = self.targets.keys() if self.fixed_targets is None else self.fixed_targets
        suffix = " (dry run)" if dry_run else ""
        issues = self.follow_ups(dry_run=dry_run, failure=failure)
        completed = targets & self.completed
        if self.reports_restart:
            completed -= self.issues.keys()
        lines = [f"{self.command}: {len(completed)} of {len(targets)} sessions {status}{suffix}.", *self.preview]
        if self.reports_restart and not dry_run:
            for key in sorted(targets, key=lambda key: (self.targets[key], key)):
                issue = issues.get(key)
                reason = (issue.reason if issue is not None else self.row_status.get(key, "The session is back"))
                if issue is None and key in self.start_errors:
                    reason = f"{reason}. {self.start_errors[key]}"
                if key in self.notice_keys:
                    reason = f"{reason.rstrip('.')}. Notice key {self.notice_keys[key]}"
                lines.append(FollowUp(self.targets[key], reason, "").line())
            for key in sorted(issues.keys() - targets):
                issue = issues[key]
                lines.append(replace(issue, step="").line())
            if self.stop_signal is not None:
                lines.append(f"{self.command}: {self.stop_signal.name} stopped the run.")
            return lines
        lines.extend(item.line() for item in sorted(issues.values(), key=lambda issue: (issue.name, issue.reason)))
        received = self.stop_signal
        actions: list[str] = []
        units = {item.unit or self.units.get(key, "") for key, item in issues.items() if item.operator or item.unit} - {""}
        if units:
            count = len(units)
            actions.append("1 unit needs a step." if count == 1 else f"{count} units need a step.")
        if any(item.unit and not (item.director_check or item.worker_inspection) for item in issues.values()):
            actions.append("The affected directors run worker.py restore.")
        if any(item.worker_inspection for item in issues.values()):
            actions.append("The affected directors inspect the workers.")
        if any(item.director_check for item in issues.values()):
            actions.append("The affected directors check the continuation message.")
        inherited = self.inherited - self.not_started.keys()
        operator_steps = dict.fromkeys(item.step for key, item in issues.items()
                                       if item.operator and key not in inherited)
        pending = sum(item.operator for key, item in issues.items() if key not in inherited)
        if pending and not units:
            count = "1 item needs a step" if pending == 1 else f"{pending} items need a step"
            actions.append(f"{count}: {' '.join(operator_steps)}")
        elif pending:
            actions.extend(operator_steps)
        elif actions and not any(item.operator for item in issues.values()):
            actions.append("Nate has no step.")
        actions.extend(f"{item.name}: {item.step}" for item in sorted(
            (item for key, item in issues.items() if key in inherited and not item.worker_inspection), key=lambda issue: issue.name))
        if received is not None:
            lines.append(f"{self.command}: {received.name} stopped the run.")
        if actions or received is None:
            lines.append(" ".join(actions) or "Nothing for you to do.")
        return lines


_BULK_REPORT: ContextVar[BulkReport | None] = ContextVar("_BULK_REPORT", default=None)
_DETACHED_CHILD: ContextVar[bool] = ContextVar("_DETACHED_CHILD", default=False)


@contextmanager
def use_report(report: BulkReport) -> Generator[None]:
    token = _BULK_REPORT.set(report)
    try:
        yield
    finally:
        _BULK_REPORT.reset(token)


def _create_log(files: ExitStack, path: Path) -> io.FileIO:
    path.parent.mkdir(parents=True, exist_ok=True)
    log = files.enter_context(io.FileIO(path, "xb"))
    _write_log(log, f"{path}\n")
    return log


def _claim_log(log: Path) -> bool:
    path = log.with_suffix(".claim")
    if path.exists():
        return False
    return create_text_atomic(path, f"{os.getpid()}\n")


def _log_claim_pid(log: Path) -> int | None:
    with suppress(OSError, ValueError):
        pid = int(log.with_suffix(".claim").read_bytes())
        if pid > 0:
            return pid
    return None


def _write_log(log: io.FileIO, text: str) -> None:
    data = text.encode("utf-8")
    if log.write(data) != len(data):
        raise OSError("Incomplete log write")
    log.flush()


class StopPlanWriteFailed(Exception):
    """The child could not save the stop plan."""


class DetachedReadinessFailed(OSError):
    """The child could not confirm readiness."""


class DetachedRowsFailed(Exception):
    """One or more session results contain unexpected errors."""


def _record_stop_plan(report: BulkReport, rows: Iterable[staff.StaffRow]) -> None:
    names = [f"{report.targets[row.id]} ({row.id})" for row in rows]
    header = "\n".join([f"Sessions to stop ({len(names)}).", *names]) + "\n"
    try:
        log = report.log_stream
        if log is None:
            raise OSError("The log is unavailable")
        _write_log(log, header)
        os.fsync(log.fileno())
        report.stop_plan_recorded = True
    except (OSError, ValueError) as error:
        raise StopPlanWriteFailed(_error_reason(error)) from error


def _background_status(command: str) -> str:
    return f"{command} runs in the background. Read its report in this log."


def _plain_terminal_step(retry: str) -> str:
    return f"Nate opens a plain terminal without a staff session. Nate runs {retry} there."


def _record_retry_step(retry: str, reason: str) -> str:
    if reason.endswith(shutdown_record.COMMAND_LIMIT):
        return _plain_terminal_step(retry)
    return "Nate waits for the command that holds the restart record lock to finish. " + _plain_terminal_step(retry)


def _report_record_busy(key: str, name: str, error: shutdown_record.RecordBusy, retry: str) -> None:
    step = _record_retry_step(retry, str(error))
    if (report := _BULK_REPORT.get()) is None:
        print(f"{name}: restart anomaly: {_error_reason(error)}. {step}", file=sys.stderr)
    else:
        report.issues[key] = FollowUp(report.targets.get(key, name), _error_reason(error), step, operator=True)


def run_command(action: Callable[[], int], command: BulkCommand) -> int:
    """Write the command output to the terminal and the same log."""
    if _DETACHED_CHILD.get():
        return action()
    path = shutdown_state_root() / "logs" / f"{command.verb}-{uuid4().hex}.log"
    report = BulkReport(path, "agents stop --all" if command.verb == "stop" else "agents restart", command.retry())
    with ExitStack() as files:
        try:
            report.log_stream = _create_log(files, path)
            # Show the path before the child can stop the caller.
            print(path, end="", flush=True)
        except (OSError, ValueError) as error:
            report.log_error = error
            print(f"Could not write the log at {path}. {_error_reason(error)}", flush=True)

        output = io.StringIO()
        try:
            with (use_report(report), worker_lifecycle.show_stop_progress(sys.stderr),
                  redirect_stdout(output), redirect_stderr(output)):
                code = action()
        except UnknownAccountName as error:
            report.issues[""] = FollowUp(report.command, _error_reason(error), "Nate selects an available account.", operator=True)
            code = 2
        except (OSError, ValueError, conf.Unusable, staff.StaffRefused, herdr_types.HerdrFailure,
                subprocess.SubprocessError) as error:
            report.failure("", report.command, _error_reason(error))
            code = 2
        log = report.log_stream
        if report.writer is LogWriter.CHILD:
            print(f"  {_background_status(report.command)}", flush=True)
            return code
        if log is not None:
            print(flush=True)
        if code and not report.issues:
            report.failure("", report.command, "Could not complete the command")
        if report.reports_restart and not command.dry_run:
            report.record_failure_notices(report.follow_ups())
        result = "\n".join(report.lines(dry_run=command.dry_run)) + "\n"
        if log is not None and report.writer is LogWriter.LOCAL:
            try:
                _write_log(log, result + report.timing_lines())
            except (OSError, ValueError) as error:
                print(f"Could not finish writing the log at {path}. {_error_reason(error)}",
                      file=sys.stderr, flush=True)
        print(result, end="", flush=True)
        return code if command.dry_run else report.exit_status(code)


@dataclass
class WorkerRestoreReports:
    attempts: dict[staff.StaffId, tuple[staff.StaffRow, RestoreReport]] = field(default_factory=dict)
    command: BulkCommand = BulkCommand()

    def resolved(self, scope: staff.StaffId) -> set[staff.StaffId]:
        attempt = self.attempts.get(scope)
        if attempt is None:
            return set()
        _owner, result = attempt
        return (result.restored | result.skipped.keys()) - result.failures.keys()

    def report(self) -> None:
        from scripts.production.worker import RestoreFailureAction

        owners: dict[staff.StaffId, staff.StaffRow] = {}
        scopes: dict[staff.StaffId, dict[staff.StaffId, RestoreReport]] = {}
        for scope, (owner, result) in self.attempts.items():
            owners[owner.id] = owner
            scopes.setdefault(owner.id, {})[scope] = result
        for owner in sorted(owners.values(), key=lambda row: (row.name, row.id)):
            restored: set[staff.StaffId] = set()
            failures: dict[staff.StaffId, tuple[str, str]] = {}
            run_failures: dict[Path, str] = {}
            skipped: dict[staff.StaffId, str] = {}
            named_skips: dict[staff.StaffId, str] = {}
            record_busy: set[staff.StaffId] = set()
            failure_actions: dict[staff.StaffId, RestoreFailureAction] = {}
            waiting_for_result: set[staff.StaffId] = set()
            for result in scopes[owner.id].values():
                restored.update(result.restored)
                failures.update(result.failures)
                run_failures.update(result.run_failures)
                skipped.update(result.skipped)
                named_skips.update(result.named_skips)
                record_busy.update(result.record_busy)
                failure_actions.update(result.failure_actions)
                waiting_for_result.update(result.waiting_for_result)
            if (bulk := _BULK_REPORT.get()) is not None:
                for identity in restored:
                    _ = bulk.targets.setdefault(identity, str(identity))
                    bulk.finish(identity)
                    if identity in waiting_for_result:
                        bulk.row_status[identity] = "The worker waits for its detached result"
                for identity, (name, reason) in failures.items():
                    label = f"{owner.name} / {name}"
                    _ = bulk.targets.setdefault(identity, label)
                    if failure_actions.get(identity) is RestoreFailureAction.INSPECT_WORKER:
                        reason = reason.removesuffix(RestoreFailureAction.INSPECT_WORKER.value).rstrip()
                    if identity in record_busy and not bulk.reports_restart:
                        step = _record_retry_step(replace(self.command, only=(identity,)).retry(), reason)
                        bulk.issues[identity] = FollowUp(label, reason, step, operator=True)
                    else:
                        bulk.failure(identity, label, reason)
                for identity, reason in skipped.items():
                    if identity in bulk.targets and identity not in restored and identity not in failures:
                        bulk.row_status[identity] = reason
                if run_failures:
                    reason = "; ".join(f"{run}: {error}" for run, error in sorted(run_failures.items()))
                    if bulk.reports_restart:
                        for identity in (owner.id,) if owner.id in bulk.targets else scopes[owner.id]:
                            detail = f"Could not reap detached runs. {reason}"
                            if (earlier := bulk.issues.get(identity)) is not None:
                                detail = f"{earlier.reason.rstrip('.')}. {detail}"
                            bulk.failure(identity, owner.name, detail)
                    else:
                        bulk.issues[f"run:{owner.id}"] = FollowUp(owner.name, f"Could not reap detached runs: {reason}", "")
                continue
            count = len(restored)
            for identity, (name, reason) in sorted(failures.items(), key=lambda item: item[1]):
                status = "restored" if identity in restored else "not restored"
                if failure_actions.get(identity) is RestoreFailureAction.INSPECT_WORKER:
                    reason = reason.removesuffix(RestoreFailureAction.INSPECT_WORKER.value).rstrip()
                detail = " ".join(reason.splitlines())
                print(f"restart anomaly: {owner.name}: worker {name} {status}: {detail}", file=sys.stderr)
            for run, reason in sorted(run_failures.items()):
                print(f"restart anomaly: {owner.name}: cannot reap detached runs in {run}: "
                      + " ".join(reason.splitlines()), file=sys.stderr)
            for identity, name in sorted(named_skips.items(), key=lambda item: item[1]):
                print(f"{owner.name}: worker {name}: {skipped[identity]}")
            not_restored = len(failures.keys() - restored)
            if not_restored:
                print(f"{owner.name}: {count} of {count + not_restored} workers restored; see anomaly")
            else:
                noun = "worker" if count == 1 else "workers"
                suffix = "; see anomaly" if failures or run_failures else ""
                print(f"{owner.name}: {count} {noun} restored{suffix}")


@dataclass
class DirectorResumeChecks:
    launched: set[staff.StaffId] = field(default_factory=set)
    checks: list[DirectorResumeCheck] = field(default_factory=list)
    replaced_panes: list[ReplacedRestartPane] = field(default_factory=list)
    worker_restores: WorkerRestoreReports = field(default_factory=WorkerRestoreReports)

    def report(self, *, before_progress: Callable[[], None] = lambda: None) -> None:
        self.worker_restores.report()
        if not self.checks and not self.replaced_panes:
            return
        before_progress()
        try:
            settings = conf.read("shutdown")
            deadline = time.monotonic() + settings.number("resume_check_seconds")
            interval = settings.number("resume_check_interval_seconds")
        except (OSError, ValueError):
            for check in self.checks:
                self.report_check(check, ResumeCheckState.UNREADABLE)
            print(f"restart check: 0 of {len(self.checks)} directors resumed")
            return
        states = [ResumeCheckState.NO_MESSAGE] * len(self.checks)
        while True:
            self.replaced_panes = [pane for pane in self.replaced_panes if not pane.finish()]
            for index, check in enumerate(self.checks):
                if states[index] is not ResumeCheckState.RESUMED:
                    states[index] = check.progress()
            if not self.replaced_panes and all(state is ResumeCheckState.RESUMED for state in states):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(interval, remaining))
        for check, state in zip(self.checks, states):
            if state is not ResumeCheckState.RESUMED:
                self.report_check(check, state)
        passed = sum(state is ResumeCheckState.RESUMED for state in states)
        if self.checks:
            print(f"restart check: {passed} of {len(self.checks)} directors resumed")
        for pane in self.replaced_panes:
            _anomaly(pane.source.row, f"source pane {pane.source.client.session}:"
                     + f"{pane.source.publication.entry['pane_id']} still has work after the restart check")

    def report_check(self, check: DirectorResumeCheck, state: ResumeCheckState) -> None:
        if (bulk := _BULK_REPORT.get()) is not None:
            if bulk.reports_restart:
                if state is not ResumeCheckState.NO_WORK:
                    row = bulk.rows.get(check.staff_id)
                    if row is not None:
                        bulk.failure(row.id, row.name, state.value)
                return
            _ = bulk.issues.setdefault(f"check:{check.name}", FollowUp(check.name, state.value,
                "The director checks the continuation message.", check.name, director_check=True))
        else:
            print(f"{check.name}: restart check: {state.value}")


class ClaudeTrustWriteFailed(OSError):
    """The shared launch already reported its failed trust write."""


class WorkerRow(Protocol):
    row: staff.StaffRow


class WorkerPanes(Protocol):
    StoppedWorker: type[WorkerRow]
    ClosedWorker: type[WorkerRow]
    def observe(self, parent: staff.StaffId, record: staff.StaffSnapshot) -> list[WorkerRow]: ...
    SelectedWorkerRows: type[WorkerRowSelection]
    def observe_parents(self, parents: list[staff.StaffRow], record: staff.StaffSnapshot, *,
                        selection: WorkerRowSelection | AllWorkers = ...
                        ) -> dict[staff.StaffId, list[WorkerRow]]: ...


class RestoreSkip(Protocol):
    @property
    def reason(self) -> str: ...


class WorkerRestore(Protocol):
    def not_restored(self, row: staff.StaffRow, record: staff.StaffSnapshot, *,
                     runs: dict[str, list[str]] | None = None) -> RestoreSkip | None: ...


class AgentsCommand(Protocol):
    def main(self, argv: list[str]) -> int: ...


class MemberLifecycle(Protocol):
    def observe_restart_stay(self, identity: str, pane: str, kind: Literal["claude", "codex"]) -> None: ...
    def has_restart_failures(self) -> bool: ...
    def restart_failure_recorded(self, identity: str) -> bool: ...
    def check_group_resume_owner(self) -> None: ...
    def pending_director_opening(self, row: staff.StaffRow
                                 ) -> code_mode.PendingDirectorOpening | code_mode.DirectorOpeningDelivery: ...
    def takeover_source_pane(self, publication: pane_launch.LaunchPublication | None
                             ) -> code_mode.TakeoverSourcePane | code_mode.NoTakeoverSourcePane: ...
    def code_mode_opening(self, row: staff.StaffRow, record: staff.StaffSnapshot, folder: Path, home: Path,
                          switch: code_mode.CodeModeSwitch, *, source_pane: code_mode.TakeoverSourcePane |
                          code_mode.NoTakeoverSourcePane = ...) -> herdr.OpeningPrompt: ...
    def confirm_director_opening(self, row: staff.StaffRow, pending: code_mode.PendingDirectorOpening,
                                 live: herdr.LiveConversation, client: herdr.Herdr) -> str: ...
    def detach(self, arguments: list[str], task: str, *, program: Path, log: Path | None = None,
               log_fd: int | None = None) -> Path: ...
    def notify_ready(self, ready_fd: int | None, *, systemd: bool) -> None: ...
    def stop(self, session: str, kind: str = "", *, deadline: float = math.inf,
             codex: herdr.CodexConversations | None = None, idle_restart: herdr.IdleRestartSource = ...,
             on_target: Callable[[staff.SessionProcessGeneration], None] | None = None) -> StopResult: ...
    def stop_unit_workers(self, unit: staff.StaffId, record: staff.StaffSnapshot, *,
                          codex: herdr.CodexConversations | None = None,
                          keep_running: frozenset[staff.StaffId] = ...,
                          failures: dict[staff.StaffId, str] | None = None) -> list[str]: ...


worker_panes = cast(WorkerPanes, cast(object, import_module("scripts.herdr.worker_panes")))
stop_resume = cast(MemberLifecycle, cast(object, import_module("scripts.agents.stop_resume")))


@dataclass(frozen=True)
class RegistryConfirmation:
    records: tuple[sessions.SessionRecord, ...]

    @property
    def live_ids(self) -> frozenset[str]:
        return frozenset(record["sessionId"] for record in self.records)


def wait_for_confirmation(session_ids: frozenset[str], timeout: float) -> RegistryConfirmation:
    deadline = time.monotonic() + timeout
    while True:
        records = tuple(record for record in sessions.live_sessions() if record["sessionId"] in session_ids)
        if session_ids <= {record["sessionId"] for record in records} or time.monotonic() >= deadline:
            return RegistryConfirmation(records)
        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))


def _error_reason(error: object) -> str:
    reason = str(error).splitlines()
    return reason[0] if reason else type(error).__name__


def _launch_failure_reason(error: Exception) -> str:
    if isinstance(error, subprocess.TimeoutExpired) or isinstance(error.__cause__, subprocess.TimeoutExpired):
        return "The launcher timed out before the detached process claimed the log"
    if isinstance(error, FileNotFoundError) and cast(object, error.filename) == "systemd-run":
        return "The systemd-run command is missing"
    if isinstance(error, subprocess.CalledProcessError):
        detail = cast(str | None, error.stderr)
        if detail and detail.strip():
            return detail.strip()
        if error.returncode < 0:
            return f"A signal stopped the launcher (signal {-error.returncode})"
        return f"The launcher returned exit status {error.returncode}"
    return _error_reason(error)


def _anomaly(row: staff.StaffRow, error: object, *, retry: str = "") -> None:
    if (report := _BULK_REPORT.get()) is not None:
        report.failure(row.id, row.name, _error_reason(error))
    else:
        step = f". Run {retry} again." if retry and isinstance(error, staff.UpkeepRowBusy) else ""
        print(f"{row.name}: restart anomaly: {_error_reason(error)}{step}", file=sys.stderr)


def _discovery_anomaly(reason: str) -> None:
    if (report := _BULK_REPORT.get()) is not None:
        report.failure("", report.command, reason)
    else:
        print(f"restart: {reason}", file=sys.stderr)


def stop_row(row: staff.StaffRow, client: herdr.Herdr, *, deadline: float = math.inf,
             codex: herdr.CodexConversations | None = None) -> bool:
    # One row's stop reads each pane once; each identity check forgets its pane before it reads again.
    with operation_deadline.within(deadline), herdr.observation_snapshot():
        try:
            record = staff.initial_snapshot()
            if record.by_id(row.id) is None:
                record = staff.StaffSnapshot((*record.rows, row))
            panes = pane_launch.reference_panes(pane_launch.StaffLaunchReference(row.id), record, client,
                pane_record.read(client.session))
            if not panes and any(pane["session_id"] == row.current_session for pane in client.panes()):
                raise herdr_types.HerdrFailure(f"would signal a process that does not run session {row.current_session}",
                                               "wrong_target")
            if len(panes) > 1:
                _anomaly(row, "duplicate panes retained; no signal sent")
                return False
            if panes and not herdr.check_target(str(row.current_session), action="signal",
                    place=herdr.HerdrPlace(client.session, str(panes[0]["pane_id"])),
                    terminal=str(panes[0].get("terminal_id", "")), client=client):
                return False
            if panes:
                # End the restore entry before the signal, so no restore revives the stopped session.
                pane_record.end(client.session, str(panes[0]["pane_id"]), str(row.current_session),
                                record=staff.StaffSnapshot((row,)))
        except (herdr_types.HerdrFailure, OSError, ValueError) as error:
            _anomaly(row, error)
            return False
        shared: StopTargetArguments = {"codex": codex} if codex is not None else {}
        report = _BULK_REPORT.get()
        if report is not None and report.reports_restart:
            shared["on_target"] = partial(report.stop_targets.__setitem__, row.id)
        result = stop_resume.stop(str(row.current_session), deadline=deadline, **shared)
        if isinstance(result, (Stopped, NotRunning)):
            return True
        _anomaly(row, result.reason if isinstance(result, StopFailed) else "session not found")
        return False


def _claude_launch_environment(account: accounts.NamedAccount | staff.SessionHome) -> dict[str, str]:
    """Render the Claude environment for a selected account or saved session home."""
    return named_account_environment(account.dir if isinstance(account, accounts.NamedAccount) else account.path)


def _saved_launch(entry: pane_record.PaneLaunch, identity: str, name: str, *,
                  record: staff.StaffSnapshot | pane_launch.StaffSnapshotRead = pane_launch.StaffSnapshotRead.CURRENT,
                  configuration: models_registry.LaunchModelConfiguration | None = None
                  ) -> tuple[Literal["claude", "codex"], dict[str, str], list[str]]:
    record = staff.initial_snapshot() if isinstance(record, pane_launch.StaffSnapshotRead) else record
    projected = pane_launch.current_launch(entry, record)
    if "staff_id" not in projected:
        projected["session_id"] = identity
        projected["name"] = name
    kind = pane_launch.saved_kind(projected)
    if kind == "claude" and configuration is None:
        configuration = models_registry.optional_launch_snapshot()
    mode = pane_record.claude_resume_mode(projected, record) if kind == "claude" else staff.NoCodeMode()
    arguments = pane_record.resume_arguments(projected, record=record, configuration=configuration, mode=mode)
    environment = configuration.environment({}) if kind == "claude" and configuration is not None else {}
    environment = code_mode.launch_environment(mode, environment)
    home = pane_launch.config_home(projected, record=record)
    if isinstance(home, staff.HomeUnknown):
        print(f"anomaly: {identity}: session home is unknown; select the normal account", file=sys.stderr)
        return kind, environment, arguments
    if kind == "codex":
        command = member_launch.codex_command(arguments, environment=environment, codex_home=home.path)
        return kind, command.environment, command.arguments
    environment.update(_claude_launch_environment(home))
    return kind, environment, arguments


def producer_first_arguments(name: str) -> tuple[Literal["claude", "codex"], list[str]]:
    """Select the configured producer settings and compact window without a resume identity."""
    configuration = models_registry.launch_snapshot()
    settings = models_registry.producer_launch_settings(name=name, configuration=configuration)
    return settings.kind, producer_arguments(name, settings, configuration)


def producer_arguments(name: str, settings: models_registry.LaunchSettings,
                       configuration: models_registry.LaunchModelConfiguration, *,
                       mode: staff.CodeMode | staff.NoCodeMode = pane_record.NORMAL_CLAUDE_RESUME) -> list[str]:
    """Build arguments for a producer from one launch configuration."""
    if settings.kind == "codex":
        arguments = member_launch.codex_command(settings=settings, operation="start").arguments
    else:
        effort = ["--effort", settings.effort] if settings.effort else []
        arguments = [*code_mode.launch_form(mode, name, remote_control=True),
                     "--model", settings.model, *effort,
                     *models_registry.compact_window_arguments("producer", instance=name, configuration=configuration),
                     "--settings", '{"disableAgentView": true}']
    return arguments


def producer_launch(row: staff.StaffRow, *, configuration: models_registry.LaunchModelConfiguration | None = None
                    ) -> tuple[Literal["claude", "codex"], dict[str, str], list[str]]:
    """Resume the producer's current conversation with its configured settings."""
    configuration = models_registry.launch_snapshot() if configuration is None else configuration
    settings = models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind, configuration=configuration)
    if settings.kind == "codex":
        command = member_launch.codex_command(operation="resume", identity=row.current_session, settings=settings)
        return settings.kind, command.environment, command.arguments
    mode = code_mode.resume_mode(row, row.current_session, {})
    arguments = producer_arguments(row.name, settings, configuration, mode=mode)
    environment = configuration.environment({}) if settings.kind == "claude" else {}
    environment = code_mode.launch_environment(mode, environment)
    return settings.kind, environment, ["--resume", str(row.current_session), *arguments]


def producer_resume(row: staff.StaffRow, entry: pane_record.PaneLaunch, *,
                    configuration: models_registry.LaunchModelConfiguration | None = None,
                    mode: staff.CodeMode | staff.NoCodeMode | pane_record.ResumeModeSource = pane_record.ResumeModeSource.SAVED
                    ) -> tuple[Literal["claude", "codex"], dict[str, str], list[str]]:
    """Keep saved launch options with the producer's current model settings; a Claude producer runs with Remote Control."""
    configuration = models_registry.launch_snapshot() if configuration is None else configuration
    settings = models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind, configuration=configuration)
    if settings.kind == "claude":
        entry = entry.copy()
        entry["remote_control"] = True
    if settings.kind != "claude":
        mode = staff.NoCodeMode()
    elif isinstance(mode, pane_record.ResumeModeSource):
        record = staff.StaffSnapshot((row,))
        mode = pane_record.claude_resume_mode(pane_launch.current_launch(entry, record), record)
    environment = configuration.environment({}) if settings.kind == "claude" else {}
    environment = code_mode.launch_environment(mode, environment)
    return settings.kind, environment, pane_record.configured_resume_arguments(
        entry, str(row.current_session), row.name, settings, configuration=configuration, mode=mode)


class NoConversationToResume(OSError):
    """The session has no launch record and no transcript that a launch can resume."""


def session_launch(identity: str, name: str) -> tuple[Literal["claude", "codex"], dict[str, str], list[str]]:
    missing: type[OSError] = NoConversationToResume
    try:
        entry = pane_record.launch_for_session(identity)
    except (OSError, ValueError) as error:
        print(f"{identity}: launch record anomaly: {str(error).splitlines()[0]}", file=sys.stderr)
        entry = None
        # The unreadable record can name a conversation.
        missing = OSError
    if entry is not None:
        return _saved_launch(entry, identity, name)
    for directory in sessions.config_dirs():
        if transcript_paths(directory / "projects", f"*/{identity}.jsonl"):
            owner = staff.initial_snapshot().by_member_reference(identity)
            mode = code_mode.resume_mode(owner, identity, {}, directory)
            return "claude", code_mode.launch_environment(mode, named_account_environment(directory)), [
                "--resume", identity, *code_mode.launch_form(mode, name, remote_control=False)]
    for directory in codex_transcript_homes():
        if transcript_paths(directory / "sessions", f"**/rollout-*{identity}.jsonl"):
            command = member_launch.codex_command(operation="resume", identity=identity, codex_home=directory)
            return "codex", command.environment, command.arguments
    raise missing(f"no transcript for {identity}")


@dataclass(frozen=True)
class PaneConversations:
    codex: herdr.CodexConversations
    names: dict[str, str]
    live_panes: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RestartObservations:
    codex: herdr.CodexConversations
    runs: dict[str, list[str]]
    pane_owners: frozenset[staff.StaffId]
    pane_names: dict[str, str]
    live_panes: frozenset[str] = frozenset()


def _observations(record: staff.StaffSnapshot, client: herdr.Herdr) -> RestartObservations:
    owners = frozenset(row.id for row in record.rows if row.kind in ("unit", "showrunner")
                       and record.find(kind="worker", parent=row.id))
    runs = unit_runs.held_by_session(os.environ.get("ROSTER_RUN_ROOT"), record=record) if owners else {}
    panes = _codex_conversations(client)
    return RestartObservations(panes.codex, runs, owners, panes.names, panes.live_panes)


def leaves_record(row: staff.StaffRow, record: staff.StaffSnapshot, *,
                  runs: dict[str, list[str]] | None = None) -> str | None:
    """Name why this row never restarts, so its id leaves the restart record; None when it can restart."""
    if base_kind(row.kind) != "worker":
        return None
    worker = cast(WorkerRestore, cast(object, import_module("scripts.production.worker")))
    skip = worker.not_restored(row, record, runs=runs)
    return None if skip is None else skip.reason


class RestoredWorkers(set[staff.StaffId]):
    """Report each worker when restore records its result."""

    def __init__(self, report: BulkReport, record: staff.StaffSnapshot) -> None:
        super().__init__()
        self.report: BulkReport = report
        self.record: staff.StaffSnapshot = record

    @override
    def add(self, element: staff.StaffId, /) -> None:
        if element in self:
            return
        super().add(element)
        row = self.record.rows_by_id.get(element)
        if row is not None:
            self.report.track(row, self.record)
            self.report.finish(element)


def _restore_workers(row: staff.StaffRow, record: staff.StaffSnapshot, *,
                     observed: RestartObservations | None = None,
                     target_account: str | accounts.AccountSelection = "",
                     reports: WorkerRestoreReports | None = None, owner_restarted: bool = True) -> str:
    from scripts.herdr.worker_panes import defer_worker_anomalies
    from scripts.production import worker

    started_panes: dict[staff.StaffId, str] = {}
    only: frozenset[staff.StaffId] | Literal["all"] = "all"
    if base_kind(row.kind) == "worker":
        parent = record.parent_of(row)
        if parent is None:
            raise OSError("worker parent is unavailable")
        members = [row]
        only = frozenset({row.id})
    elif base_kind(row.kind) in ("unit", "showrunner"):
        if owner_restarted and (bulk := _BULK_REPORT.get()) is not None:
            bulk.finish(row.id)
        parent = row
        members = record.children(parent.id, "worker")
        if not members:
            return ""
    else:
        return ""
    bulk = _BULK_REPORT.get()
    if bulk is not None:
        bulk.rows.update((member.id, member) for member in members)
    report = (worker.RestoreReport(restored=RestoredWorkers(bulk, record))
              if bulk is not None and bulk.reboot else worker.RestoreReport())
    began = time.monotonic()
    try:
        with defer_worker_anomalies():
            result = worker.restore(parent.id, record=record, only=only, started_panes=started_panes,
                account=target_account if only != "all" else "",
                runs=observed.runs if observed is not None else None,
                codex=observed.codex if observed is not None else herdr.CodexLaunchRead.CURRENT, report=report,
                mode=worker.RestoreMode.RESTART if reports is not None else worker.RestoreMode.DIRECT)
    except (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        for member in members:
            if member.id not in report.restored:
                _ = report.failures.setdefault(member.id, (member.name, _error_reason(error)))
        result = worker.ExitCode.UNCERTAIN
    finally:
        if bulk is not None:
            group_duration = time.monotonic() - began
            for member in members:
                if member.id in report.elapsed:
                    bulk.record_time(member.id, "worker restore", report.elapsed[member.id])
                else:
                    bulk.record_time(member.id, "worker restore group", group_duration)
    if started_panes and stop_resume.has_restart_failures():
        for member in members:
            if pane := started_panes.get(member.id):
                try:
                    kind = pane_launch.native_kind(member)
                    if kind == "claude" or kind == "codex":
                        stop_resume.observe_restart_stay(member.current_session, pane, kind)
                except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                    _anomaly(member, f"could not confirm the restart stay: {error}")
    if reports is None:
        account = target_account if isinstance(target_account, str) else target_account.label
        WorkerRestoreReports({row.id: (parent, report)}, BulkCommand(account=account)).report()
    else:
        reports.attempts[row.id] = parent, report
    if result != worker.ExitCode.OK:
        raise WorkerRestoreIncomplete(f"Worker restore is incomplete for {parent.name}")
    return started_panes.get(row.id, "")


def restore_profile_move_workers(director: staff.StaffId) -> None:
    """Resolve child accounts after the test director releases its move locks."""
    from scripts.production import worker

    record = staff.initial_snapshot()
    row = record.by_id(director)
    if row is None or not is_test_kind(row.kind):
        raise ValueError("the moved test director is unavailable")
    children = record.find(kind="test_worker", parent=row.id)
    for child in children:
        if not is_test_kind(child.kind):
            continue
        configured = member_launch.configured_launch(child.id)
        selected = accounts.configured_launch_account(configured)
        group = "workers" if configured.account.tool == "codex" else moves.member_group(child)
        with moves.use_move_launch_account(child.id, group, configured.account.label):
            restored = worker.restore(row.id, record=record, only=frozenset({child.id}), account=selected)
        if restored != worker.ExitCode.OK:
            raise OSError(f"{child.name}: worker restore is unconfirmed")
    live_children = frozenset(child.id for child in children if not is_test_kind(child.kind))
    if live_children and worker.restore(row.id, record=record, only=live_children) != worker.ExitCode.OK:
        raise OSError(f"{row.name}: worker restore is unconfirmed")


def pane_holds_other_work(client: herdr.Herdr, pane_id: str, identity: str) -> bool:
    fresh = next((pane for pane in client.panes() if pane["pane_id"] == pane_id), None)
    if fresh is None:
        return False
    activity = client.pane_activity(pane_id)
    if ((fresh["session_id"] and fresh["session_id"] != identity)
            or not isinstance(activity, herdr.PaneAtShell)):
        print(f"{pane_id}: pane close anomaly: pane holds other work; kept open", file=sys.stderr)
        return True
    return False


def _place_conversation(row: staff.StaffRow, folder: Path) -> None:
    """Move a stopped Claude conversation into its launch folder's project before the resume."""
    from scripts.worktree import worktree_links

    match worktree_links.place_conversation(str(row.current_session), folder):
        case worktree_links.ConversationKept(reason=reason):
            _anomaly(row, f"conversation file kept in place: {reason}")
        case worktree_links.ConversationPlaced(moved=moved):
            if moved:
                print(f"{row.name}: conversation moved to the project folder of {folder}")


def _finish_takeover_source(row: staff.StaffRow, record: staff.StaffSnapshot, client: herdr.Herdr,
                            pending: code_mode.PendingDirectorOpening, pane: str,
                            resume_checks: DirectorResumeChecks | NoDirectorResumeChecks) -> None:
    source = pending.source_pane
    if not isinstance(source, code_mode.TakeoverSourcePane) or (source.server == client.session and source.pane == pane):
        return
    if source.server == os.environ.get("HERDR_SESSION") and source.pane == os.environ.get("HERDR_PANE_ID"):
        return
    from scripts.agents.launch_names import LaunchNames

    try:
        entry = pane_record.read_strict(source.server).get(source.pane)
        if entry is None or entry["written_at"] != source.written_at:
            return
        old = replace(row, current_session=pending.source)
        current = replace(row, current_session=pending.session, home=staff.SessionHome(pending.home))
        current_record = replace(record, rows=tuple(current if item.id == row.id else item for item in record.rows))
        names = LaunchNames(current_record)
        publication = pane_launch.LaunchPublication(pane_record.record_path(source.server), entry)
        source_client = client if source.server == client.session else herdr.Herdr(source.server)
        retained = RetainedRestartPane(old, publication, source_client, source.terminal)
        destination = pane_record.record_path(client.session)
        cleanup = ReplacedRestartPane(retained, client, destination, pane_launch.resume_attempt(destination, pane),
                                      names.resume_proof(entry, names.resume(entry)), keep_destination=True)
        if not cleanup.finish():
            if isinstance(resume_checks, DirectorResumeChecks):
                resume_checks.replaced_panes.append(cleanup)
            else:
                DirectorResumeChecks(replaced_panes=[cleanup]).report()
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        _anomaly(row, error)


@dataclass(frozen=True)
class PausedRestartNotice:
    why: str
    pause: staff.Paused

    def for_backend(self, backend: Literal["claude", "codex"]) -> herdr.OpeningPrompt:
        return herdr.OpeningPrompt(resume_message.resume_message(self.why, pause=self.pause, backend=backend))


def start_row(row: staff.StaffRow, record: staff.StaffSnapshot, client: herdr.Herdr, *,
              present: bool = False, target_account: str | accounts.AccountSelection = "", deadline: float = math.inf,
              resolver: session_staff.RowResolver | None = None,
              worker_scope: WorkerRestartScope = WorkerRestartScope.FOLLOW_OWNER,
              observed: RestartObservations | None = None,
              opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt | PausedRestartNotice = NO_RESTART_MESSAGE,
              resume_checks: DirectorResumeChecks | NoDirectorResumeChecks = NoDirectorResumeChecks.CURRENT,
              live_worker_recovery: LiveWorkerRecovery = LiveWorkerRecovery.LEAVE_RUNNING,
              success_report: RestartSuccessReport = RestartSuccessReport.START_ROW,
              configuration: models_registry.LaunchModelConfiguration | None = None,
              source_switch: code_mode.CodeModeSwitch | code_mode.ResumeConversation = code_mode.ResumeConversation.CURRENT,
              takeover_mode: PendingTakeoverMode = PendingTakeoverMode.STANDARD,
              idle_restart: IdleAgentRestart | RegularRestart = RegularRestart.CURRENT) -> str:
    paused_restart = isinstance(opening, PausedRestartNotice)
    restore_workers = (partial(_restore_workers, reports=resume_checks.worker_restores)
                       if isinstance(resume_checks, DirectorResumeChecks) else _restore_workers)

    def finish_start(pane: str, check: DirectorResumeCheck | NoDirectorResumeChecks = NoDirectorResumeChecks.CURRENT,
                     *, identity: str, kind: Literal["claude", "codex"],
                     takeover_confirmed: bool = False) -> str:
        try:
            client.remember_row_tab(str(row.id), pane)
            if present:
                client.focus_tab_of(pane)
                client.close_startup_workspaces(pane.split(":", 1)[0])
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            _anomaly(row, error)
        if isinstance(resume_checks, DirectorResumeChecks) and isinstance(check, DirectorResumeCheck):
            resume_checks.checks.append(check)
        if stop_resume.restart_failure_recorded(identity):
            stop_resume.observe_restart_stay(identity, pane, kind)
        if worker_scope is WorkerRestartScope.FOLLOW_OWNER:
            try:
                _ = (restore_workers(row, record) if observed is None else
                     restore_workers(row, record, observed=observed))
            except Exception as error:
                if not takeover_confirmed or takeover_mode is PendingTakeoverMode.STANDARD:
                    raise
                _anomaly(row, f"worker restore failed: {moves.move_failure_reason(_error_reason(error))}")
        if success_report is RestartSuccessReport.START_ROW:
            print(f"{row.name}: restarted")
        return pane

    def finish_takeover(pane: str, pending: code_mode.PendingDirectorOpening,
                        check: DirectorResumeCheck | NoDirectorResumeChecks = NoDirectorResumeChecks.CURRENT) -> str:
        _finish_takeover_source(row, record, client, pending, pane, resume_checks)
        result = finish_start(pane, check, identity=pending.session, kind="claude", takeover_confirmed=True)
        pending.confirm()
        return result

    with operation_deadline.within(deadline):
        live = (idle_restart if isinstance(idle_restart, IdleAgentRestart) else
                herdr.read_conversation(str(row.current_session)) if observed is None else
                herdr.read_conversation(str(row.current_session), codex=observed.codex))
        if (bulk := _BULK_REPORT.get()) is not None and bulk.named_restart and isinstance(live, herdr.StoppedConversation):
            _ = bulk.discovery.setdefault(row.id, NamedSessionState.STOPPED)
        pending = stop_resume.pending_director_opening(row)
        if isinstance(pending, code_mode.PendingDirectorOpening):
            if isinstance(idle_restart, IdleAgentRestart):
                raise OSError("The session has a pending takeover")
            pending_live = live if pending.session == row.current_session else herdr.read_conversation(pending.session, "claude")
            if isinstance(live, herdr.UnknownConversation) or isinstance(pending_live, herdr.UnknownConversation):
                unknown = pending_live if isinstance(pending_live, herdr.UnknownConversation) else live
                assert isinstance(unknown, herdr.UnknownConversation)
                raise OSError(f"{row.name}: cannot prove the takeover session state: {' '.join(unknown.reason.splitlines())}")
            if pending.session != row.current_session and isinstance(pending_live, herdr.LiveConversation) and isinstance(live, herdr.LiveConversation):
                raise OSError(f"{row.name}: the source session and the pending takeover both run")
            if isinstance(pending_live, herdr.LiveConversation) and (
                    pending.session == row.current_session or isinstance(live, herdr.StoppedConversation)):
                pane = stop_resume.confirm_director_opening(row, pending, pending_live, client)
                return finish_takeover(pane, pending)
            if (takeover_mode is not PendingTakeoverMode.LIVE_REPLACEMENT_ONLY
                    and pending.session != row.current_session and isinstance(live, herdr.StoppedConversation)):
                pending.confirm()
                pending = code_mode.DirectorOpeningDelivery.COMPLETE
        if takeover_mode is PendingTakeoverMode.LIVE_REPLACEMENT_ONLY:
            raise OSError(SAME_PANE_CONTINUATION_REFUSAL)
        if isinstance(live, herdr.LiveConversation):
            if live.pids:
                member_account.repair_home(row, live.kind, live.pids[0])
            if base_kind(row.kind) == "worker" and live_worker_recovery is LiveWorkerRecovery.RESTORE_BEFORE_REMOVAL:
                return restore_workers(row, record, observed=observed, target_account=target_account)
            if base_kind(row.kind) != "worker" and worker_scope is WorkerRestartScope.FOLLOW_OWNER:
                _ = (restore_workers(row, record) if observed is None else
                     restore_workers(row, record, observed=observed))
            print(f"{row.name}: unchanged")
            return ""
        if isinstance(live, herdr.UnknownConversation):
            herdr.conversation_note(live)
        if base_kind(row.kind) == "worker" and not isinstance(idle_restart, IdleAgentRestart):
            return restore_workers(row, record, observed=observed, target_account=target_account)
        from scripts.agents import remote
        if isinstance(idle_restart, IdleAgentRestart):
            machine, folder = remote.local_machine(), Path(idle_restart.foreground.cwd)
        else:
            machine, folder = shutdown_record.launch_folder(row, record, resolver=resolver)
        if machine != remote.local_machine():
            raise ValueError(f"{row.name}: session is on {machine}")
        from scripts.agents.launch_names import LaunchNames

        names = LaunchNames(record)
        publication = pane_record.publication_for_session(str(row.current_session), record=record)
        original = publication.entry if publication is not None else None
        if isinstance(idle_restart, IdleAgentRestart):
            foreground = idle_restart.foreground
            original = pane_record.launch(idle_restart.source.pane, row.current_session, foreground.cwd,
                foreground.process.environment, foreground.arguments, kind=idle_restart.source.kind)
        projected = names.resume(original) if original is not None else None
        test_role = is_test_kind(row.kind)
        if base_kind(row.kind) == "producer":
            if test_role and configuration is None:
                configuration = models_registry.launch_snapshot()
            kind, environment, arguments = (producer_resume(row, original, configuration=configuration)
                if original is not None else producer_launch(row, configuration=configuration))
            if test_role and configuration is not None:
                environment = configuration.environment(environment)
        elif isinstance(pending, code_mode.PendingDirectorOpening) and original is None:
            kind = "claude"
            environment = code_mode.launch_environment(staff.CodeMode(), {})
            arguments = code_mode.launch_form(staff.CodeMode(), row.name, remote_control=True)
        else:
            kind, environment, arguments = (_saved_launch(original, str(row.current_session), row.name, record=record,
                                                            configuration=configuration)
                if original is not None else session_launch(str(row.current_session), row.name))
            if original is None and kind == "claude":
                configuration = models_registry.optional_launch_snapshot()
                environment = configuration.environment(environment)
                role = base_kind(row.kind)
                if role != "session":
                    arguments = [*arguments, *models_registry.compact_window_arguments(
                        role, member=row, record=record, session_id=row.current_session, configuration=configuration)]
        switch = source_switch
        if (kind == "claude" and isinstance(switch, code_mode.ResumeConversation)
                and isinstance(pending, code_mode.DirectorOpeningDelivery) and not isinstance(idle_restart, IdleAgentRestart)):
            home = pane_launch.config_home(projected, record=record) if projected is not None else row.home
            switch = code_mode.switch_for(row, home)
            if isinstance(switch, code_mode.ResumeConversation):
                _place_conversation(row, Path(folder))
        mode = (staff.CodeMode() if isinstance(switch, code_mode.CodeModeSwitch) or isinstance(pending, code_mode.PendingDirectorOpening)
                or environment.get(code_mode.CODE_MODE_ENV) == "1" else staff.NoCodeMode())
        if row.kind == "session":
            configured = member_launch.LaunchWithoutStaff()
        elif isinstance(idle_restart, IdleAgentRestart) and base_kind(row.kind) == "worker":
            configured = member_launch.configured_launch(row.id, worker_family=idle_restart.source.kind)
        elif test_role and configuration is not None:
            configured = member_launch.configured_launch(row.id, configuration=configuration, resume_family=kind)
        else:
            configured = member_launch.configured_launch(row.id, resume_family=kind)
        if isinstance(configured, member_launch.ConfiguredLaunch):
            selected = accounts.configured_launch_account(configured)
        else:
            selected = member_account.resume_account(kind, row, to=target_account)
        implicit = (member_account.implicit_claude_resume(row, projected, target_account)
                    if projected is not None else pane_launch.SelectedClaudeAccount.USE_SELECTION)
        configuration_environment = {key: environment[key] for key in models_registry.OPERATION_ENVIRONMENT[:1]
                                     if key in environment}
        if isinstance(implicit, pane_launch.ImplicitClaudeHome):
            environment = configuration_environment
        elif isinstance(selected, accounts.NamedAccount):
            environment = _claude_launch_environment(selected)
            environment.update(configuration_environment)
        else:
            environment = member_launch.codex_command(codex_home=selected.home).environment
            if test_role:
                environment.update(configuration_environment)
        if projected is not None:
            environment = {**names.environment(projected), **environment}
        launch_name = row.name
        if isinstance(idle_restart, IdleAgentRestart) and base_kind(row.kind) == "worker":
            from scripts.herdr import worker_panes

            parent = record.parent_of(row)
            if parent is None:
                raise OSError("The worker has no director")
            launch_name = worker_panes.agent_name(parent, row.name)
            source_environment = idle_restart.foreground.process.environment
            for key in ("HOME", "UNIT_TEAM_ROLE", "UNIT_RUN_DIR"):
                if key in source_environment:
                    environment[key] = source_environment[key]
            if kind == "claude":
                arguments = ["--resume", row.current_session,
                             *code_mode.fresh_arguments(idle_restart.foreground.arguments[1:]),
                             *code_mode.launch_form(mode, row.name, remote_control=bool(projected and projected["remote_control"]))]
        remove = herdr.NO_ENVIRONMENT_REMOVALS
        if isinstance(implicit, pane_launch.ImplicitClaudeHome):
            environment = implicit.environment(environment)
            remove = frozenset({"CLAUDE_CONFIG_DIR"})
        if kind == "claude":
            if isinstance(mode, staff.NoCodeMode) and code_mode.CODE_MODE_ENV in environment.keys() | os.environ.keys():
                remove |= {code_mode.CODE_MODE_ENV}
            environment = code_mode.launch_environment(mode, environment)
        settings = conf.read("shutdown")
        start_seconds = settings.number("start_seconds")
        reuse_deadline = time.monotonic() + operation_deadline.remaining(start_seconds)
        workspace = herdr.row_workspace(row, record, row.name)
        caller_pane = os.environ.get("HERDR_PANE_ID", "") if isinstance(switch, code_mode.CodeModeSwitch) else ""
        if isinstance(idle_restart, IdleAgentRestart):
            destination = idle_restart.destination
        elif base_kind(row.kind) == "producer":
            destination = client.producer_row_tab(str(row.id), row.name, workspace, record=record)
        elif caller_pane and original is not None and original["pane_id"] == caller_pane:
            destination = herdr.NewTab(workspace, row.name)
        else:
            destination = client.saved_row_tab(str(row.id), row.name, workspace)
        selected_home = selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home
        if isinstance(idle_restart, IdleAgentRestart):
            source_home = process_account_home(idle_restart.foreground.process.environment,
                                               "CLAUDE_CONFIG_DIR" if kind == "claude" else "CODEX_HOME", kind)
            if selected_home.resolve() != source_home.resolve():
                raise ValueError("The configured account differs from the running account")
        if isinstance(switch, code_mode.CodeModeSwitch):
            if kind != "claude":
                raise ValueError(f"{row.name}: the Code Mode takeover requires Claude")
            arguments = [*code_mode.fresh_arguments(arguments), *code_mode.launch_form(mode, row.name, remote_control=True)]
            source_pane_proof = stop_resume.takeover_source_pane(publication)
            opening = stop_resume.code_mode_opening(row, record, Path(folder), selected_home, switch, source_pane=source_pane_proof)
        elif isinstance(pending, code_mode.PendingDirectorOpening):
            saved_transcript = transcript_paths(pending.home / "projects", f"*/{pending.session}.jsonl")
            selector = "--resume" if saved_transcript else "--session-id"
            arguments = [selector, pending.session, *code_mode.fresh_arguments(arguments),
                         *code_mode.launch_form(mode, row.name, remote_control=True)]
            opening = NO_RESTART_MESSAGE
        elif isinstance(opening, PausedRestartNotice):
            opening = opening.for_backend(kind)
        expectation = None
        if base_kind(row.kind) == "producer":
            if configuration is not None and models_registry.producer_profile_is_bound(row.name, configuration):
                profile = models_registry.producer_launch_settings(name=row.name, staff_id=row.id, kind=row.kind, configuration=configuration)
                expectation = pane_record.producer_launch_request(
                    row, row.current_session, Path(folder), selected_home, profile, configuration)
            else:
                expectation = pane_launch.ProducerLaunchRequest(row.id, row.current_session, kind, Path(folder), selected_home)
            environment = expectation.environment(environment)
        if test_role:
            environment.update(phase_reservation.retained_phase_environment(row))
        prepared = herdr.prepare_session_environment(str(row.current_session), str(folder), environment, remove)
        if isinstance(prepared, nix_env.Refused):
            raise OSError(str(prepared))
        if isinstance(implicit, pane_launch.ImplicitClaudeHome):
            prepared = replace(prepared, env=implicit.environment(prepared.env), claude_home=implicit,
                               unset_environment=(prepared.unset_environment | remove) - {"HOME"})
        if kind == "claude":
            launch_environment = code_mode.launch_environment(mode, prepared.env)
            unset = prepared.unset_environment
            if code_mode.CODE_MODE_ENV in prepared.env and code_mode.CODE_MODE_ENV not in launch_environment:
                unset |= {code_mode.CODE_MODE_ENV}
            prepared = replace(prepared, env=launch_environment, unset_environment=unset)
        target: herdr.NewTab | herdr.ExistingPane = destination
        source_pane: pane_launch.ResumeSourcePane | pane_launch.ResumeSourceAbsent = pane_launch.ResumeSourceAbsent.CURRENT
        exiting_source: RetainedRestartPane | pane_launch.ResumeSourceAbsent = pane_launch.ResumeSourceAbsent.CURRENT
        source_client = client
        if not isinstance(idle_restart, IdleAgentRestart):
            try:
                if publication is not None and publication.path != pane_record.record_path(client.session):
                    source_client = herdr.Herdr(publication.path.stem)
                entries = ({original["pane_id"]: original} if original is not None else {})
                locations = [dict(pane) for pane in source_client.panes()]
                evidence = pane_launch.NativePaneEvidence(locations, source_client.scan_row_panes(record, locations))
                panes = pane_launch.reference_panes(pane_launch.StaffLaunchReference(row.id), record, source_client,
                                                    entries, evidence=evidence)
                if not panes and publication is not None and original is not None:
                    retained = next((pane for pane in locations if pane["pane_id"] == original["pane_id"]
                                     and any(unknown.pane == pane["pane_id"] for unknown in evidence.scan.unknown)), None)
                    if retained is not None:
                        exiting_source = RetainedRestartPane(row, publication, source_client, str(retained.get("terminal_id", "")))
                        state = exiting_source.state()
                        while state is RetainedPaneState.EXITING:
                            remaining = reuse_deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            time.sleep(operation_deadline.remaining(min(0.1, remaining)))
                            state = exiting_source.state()
                        source_pane = pane_launch.ResumeSourcePane(original["pane_id"])
                        if state is RetainedPaneState.SHELL:
                            panes = [retained]
                            if base_kind(row.kind) == "producer" and source_client.session == client.session:
                                target = client.producer_row_tab(str(row.id), row.name, workspace, record=record)
                        elif state is RetainedPaneState.FOREIGN:
                            source_pane = pane_launch.ResumeSourceAbsent.OTHER_OWNER
                if len(panes) > 1:
                    _anomaly(row, "duplicate panes retained")
                elif panes:
                    pane = panes[0]
                    source_pane = pane_launch.ResumeSourcePane(str(pane["pane_id"]))
                    if (base_kind(row.kind) != "producer" and source_client.session == client.session
                            and str(pane["pane_id"]) != caller_pane
                            and pane.get("terminal_id")
                            and (pane in evidence.scan.found.get(row.id, ())
                                 or isinstance(client.pane_activity(str(pane["pane_id"])), herdr.PaneAtShell))):
                        target = herdr.ExistingPane(str(pane["pane_id"]), str(pane["terminal_id"]))
                elif original is not None and not any(pane["pane_id"] == original["pane_id"] for pane in locations):
                    source_pane = pane_launch.ResumeSourcePane(original["pane_id"])
                elif original is not None and any(pane["pane_id"] == original["pane_id"]
                        for owner_id, matches in evidence.scan.found.items() if owner_id != row.id for pane in matches):
                    source_pane = pane_launch.ResumeSourceAbsent.OTHER_OWNER
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                _anomaly(row, error)
        # Read liveness again immediately before the launch.
        current = (live if isinstance(idle_restart, IdleAgentRestart) else
                   herdr.read_conversation(str(row.current_session), kind) if observed is None else
                   herdr.read_conversation(str(row.current_session), kind, codex=observed.codex))
        if isinstance(current, herdr.LiveConversation):
            if current.pids:
                member_account.repair_home(row, current.kind, current.pids[0])
            if worker_scope is WorkerRestartScope.FOLLOW_OWNER:
                _ = (restore_workers(row, record) if observed is None else
                     restore_workers(row, record, observed=observed))
            print(f"{row.name}: unchanged")
            return ""
        if isinstance(current, herdr.UnknownConversation):
            if isinstance(switch, code_mode.CodeModeSwitch) or isinstance(pending, code_mode.PendingDirectorOpening):
                raise OSError(f"{row.name}: cannot verify the session stopped: {' '.join(current.reason.splitlines())}")
            if not isinstance(live, herdr.UnknownConversation):
                herdr.conversation_note(current)
        operation_deadline.check()
        if kind == "claude":
            layout = (agent_accounts.ClaudeConfigLayout.IMPLICIT if isinstance(implicit, pane_launch.ImplicitClaudeHome)
                      else agent_accounts.ClaudeConfigLayout.EXPLICIT)
            accounts.check_claude_launch_credit(agent_accounts.ClaudeConfigHome(selected_home, layout),
                                                datetime.now(timezone.utc))
            code_mode.ensure_launch(environment)
        check: DirectorResumeCheck | NoDirectorResumeChecks = NoDirectorResumeChecks.CURRENT
        retained_terminal = ""
        adoption_deadline = 0.0
        if isinstance(opening, herdr.OpeningPrompt):
            native = "" if isinstance(switch, code_mode.CodeModeSwitch) else str(row.current_session)
            transcript = herdr.SessionTranscript(selected_home, native)
            opening = replace(opening, transcript=transcript)
            since = datetime.now(timezone.utc)
            if kind == "claude":
                opening = opening.prepare_for_launch(since)
            if (not paused_restart and base_kind(row.kind) in ("unit", "showrunner")
                    and (isinstance(resume_checks, DirectorResumeChecks) or isinstance(idle_restart, IdleAgentRestart))):
                reader = (cast(herdr.TranscriptCursor, opening.cursor) if kind == "claude" else
                          CodexResumeTranscript(transcript, since))
                if isinstance(reader, CodexResumeTranscript):
                    reader.skip_existing_turns()
                progress = DirectorResumeCheck(row.name, opening.text, reader, str(row.id))
                check = progress
                if isinstance(reader, herdr.TranscriptCursor):
                    cursor = reader
                    before_prompt = opening.before_prompt

                    def native_transcript(actual: herdr.SessionTranscript) -> object:
                        if cursor.transcript != actual:
                            progress.reader = herdr.TranscriptCursor(actual, cursor.since)
                        return before_prompt(actual)

                    opening = replace(opening, before_prompt=native_transcript)
        if isinstance(idle_restart, IdleAgentRestart):
            if (kind != idle_restart.source.kind or member_launch.session_reference(kind, arguments) != row.current_session
                    or isinstance(configured, member_launch.ConfiguredLaunch) and configured.account.tool != kind):
                raise ValueError("The launch does not resume the source conversation")
            stop_resume.check_group_resume_owner()
            idle_restart.stop(row.id)
            current = herdr.read_conversation(str(row.current_session), kind)
            if not isinstance(current, herdr.StoppedConversation):
                raise OSError(current.reason if isinstance(current, herdr.UnknownConversation) else "The source still runs")
        with (pane_launch.producer_launch_request(expectation) if expectation is not None else nullcontext()):
            launch_seconds = (max(start_seconds, settings.number("opening_prompt_seconds"))
                              if kind == "claude" and isinstance(opening, herdr.OpeningPrompt) else start_seconds)
            launch_limit = limit_stops.ConfigLimit(
                "shutdown", "start_seconds" if launch_seconds == start_seconds else "opening_prompt_seconds")
            launch_work = f"restart of {row.name}: {kind} start not confirmed"
            allowed = operation_deadline.remaining(launch_seconds)
            began = time.monotonic()
            lookup: AgentLookupArguments = {"agent": row.name}
            if isinstance(switch, code_mode.CodeModeSwitch):
                lookup = {"agent": row.current_session, "agent_name": row.name}
            elif isinstance(idle_restart, IdleAgentRestart):
                lookup = {"agent": row.id, "agent_name": launch_name}
            elif kind == "codex" and isinstance(resume_checks, DirectorResumeChecks):
                lookup["retain_start"] = True
            try:
                if kind == "codex":
                    arguments = member_launch.codex_command(arguments, trust_folder=folder).arguments
                stop_resume.check_group_resume_owner()
                launched_at = datetime.now(timezone.utc)
                try:
                    result = herdr.launch_prepared_agent(client.session, target, prepared, kind,
                        arguments, opening if kind == "claude" else NO_RESTART_MESSAGE, int(allowed * 1000), **lookup,
                        reported_unknown=(current.reason if isinstance(current, herdr.UnknownConversation) else
                                          live.reason if isinstance(live, herdr.UnknownConversation) else ""),
                        codex=observed.codex if observed is not None else herdr.CodexLaunchRead.CURRENT, client=client,
                        configured=configured)
                finally:
                    if (bulk := _BULK_REPORT.get()) is not None:
                        bulk.step_time(row.id, "launch and initial readiness", began)
                try:
                    if (isinstance(result.outcome, herdr.RetainedAgentStart)
                            and isinstance(switch, code_mode.ResumeConversation)
                            and not isinstance(pending, code_mode.PendingDirectorOpening)):
                        adoption_started = time.monotonic()
                        retained_terminal = result.outcome.terminal
                        try:
                            adoption_deadline = adoption_started + operation_deadline.remaining(launch_seconds)
                            outcome = client.adopt_restart(result.pane, result.outcome, str(row.current_session), kind,
                                opening if kind == "claude" else NO_RESTART_MESSAGE, launched_at, adoption_deadline,
                                name=launch_name)
                            result = replace(result, outcome=outcome)
                        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                            raise RestartReadinessUnconfirmed(f"Last readiness condition: {_error_reason(error)}") from error
                        finally:
                            if (bulk := _BULK_REPORT.get()) is not None:
                                bulk.step_time(row.id, "adopt", adoption_started)
                    elif (not isinstance(resume_checks, DirectorResumeChecks)
                            and kind == "claude" and isinstance(opening, herdr.OpeningPrompt)
                            and isinstance(result.outcome, herdr.ClaudeStartupUnconfirmed)):
                        with suppress(TimeoutError, OSError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                            retried = client.submit_opening_prompt(result.pane, opening, launched_at,
                                int(operation_deadline.remaining(launch_seconds) * 1000))
                            if retried.state == "confirmed":
                                result = replace(result, outcome=retried)
                    if (isinstance(result.outcome, herdr.PromptNotSubmitted) and result.outcome.state == "unknown"
                            and isinstance(opening, herdr.OpeningPrompt) and isinstance(opening.cursor, herdr.TranscriptCursor)):
                        receipt = opening.cursor.submitted_prompt(script_prompt(opening.text))
                        if isinstance(receipt, herdr.PromptSubmitted):
                            result = replace(result, outcome=receipt)
                finally:
                    if isinstance(resume_checks, DirectorResumeChecks) and (
                            not isinstance(result.outcome, herdr.PromptNotSubmitted) or result.outcome.agent_started):
                        resume_checks.launched.add(row.id)
            except Exception:
                limit_stops.record_spent(launch_limit, launch_seconds, allowed, time.monotonic() - began, launch_work)
                raise
        if (not isinstance(result.outcome, (herdr.PromptSubmissionNotRequired, herdr.ClaudeTrustNotWritten))
                and result.outcome.state != "confirmed"):
            limit_stops.record_spent(launch_limit, launch_seconds, allowed, time.monotonic() - began, launch_work)
        if isinstance(result.outcome, herdr.ClaudeTrustNotWritten):
            raise ClaudeTrustWriteFailed(result.outcome.reason)
        if not isinstance(result.outcome, herdr.PromptSubmissionNotRequired) and result.outcome.publication_error is not None:
            raise OSError(f"staff publication failed: {result.outcome.publication_error}")
        if (not isinstance(result.outcome, herdr.PromptSubmissionNotRequired)
                and result.outcome.state != "confirmed"):
            if isinstance(switch, code_mode.ResumeConversation) and isinstance(target, herdr.ExistingPane) and not target.terminal:
                return result.pane
            reason = result.outcome.reason
            if isinstance(resume_checks, DirectorResumeChecks):
                reason = reason.split("; The resume prompt was not sent", 1)[0]
                reason = reason.split("; Herdr could not confirm the resume prompt", 1)[0]
                if not isinstance(result.outcome, herdr.AgentNotStarted):
                    raise RestartReadinessUnconfirmed(f"Last readiness condition: {reason}")
            raise OSError(reason)
        if isinstance(pending, code_mode.PendingDirectorOpening):
            current = herdr.read_conversation(pending.session, "claude")
            if not isinstance(current, herdr.LiveConversation):
                raise OSError(f"{row.name}: cannot prove the restarted takeover session {pending.session}")
            pane = stop_resume.confirm_director_opening(row, pending, current, client)
            return finish_takeover(pane, pending)
        if isinstance(switch, code_mode.CodeModeSwitch):
            pending = stop_resume.pending_director_opening(row)
            if not isinstance(pending, code_mode.PendingDirectorOpening):
                raise OSError(f"{row.name}: the takeover session binding is unavailable")
            return finish_takeover(result.pane, pending, check)
        if kind == "codex" and isinstance(opening, herdr.OpeningPrompt):
            reason = ""
            try:
                terminal = idle_restart.destination.terminal if isinstance(idle_restart, IdleAgentRestart) else retained_terminal
                if terminal:
                    client.check_command_target(result.pane, terminal, target=row.current_session, codex=True)
                client.prompt(result.pane, opening.text, target=str(row.current_session))
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                reason = f"Could not send the continuation message: {_error_reason(error)}"
            if retained_terminal or isinstance(idle_restart, IdleAgentRestart):
                receipt_deadline = adoption_deadline if retained_terminal else time.monotonic() + operation_deadline.remaining(start_seconds)
                receipt = (check.reader if isinstance(check, DirectorResumeCheck) and isinstance(check.reader, CodexResumeTranscript)
                           else CodexResumeTranscript(herdr.SessionTranscript(selected_home, row.current_session), launched_at))
                while receipt.progress(opening.text) not in (ResumeCheckState.NO_WORK, ResumeCheckState.RESUMED):
                    remaining = receipt_deadline - time.monotonic()
                    if remaining <= 0:
                        raise RestartReadinessUnconfirmed(reason or "The continuation message has no transcript receipt")
                    time.sleep(min(settings.number("resume_check_interval_seconds"), remaining))
            elif reason:
                if (bulk := _BULK_REPORT.get()) is not None:
                    if bulk.reports_restart:
                        raise RestartReadinessUnconfirmed(reason)
                    bulk.issues[f"check:{row.name}"] = FollowUp(row.name, reason,
                        "The director checks the continuation message.", row.name, director_check=True)
                else:
                    _anomaly(row, reason)
        if base_kind(row.kind) == "producer":
            home = selected.dir if isinstance(selected, accounts.NamedAccount) else selected.home
            try:
                _ = staff.set_home(row.id, staff.SessionHome(home.absolute()))
            except (staff.StaffUnreadable, staff.StaffNotFound) as error:
                _anomaly(row, error)
        path = pane_record.record_path(client.session)
        if (not isinstance(idle_restart, IdleAgentRestart) and publication is not None and original is not None and projected is not None
                and (publication.path != path or result.pane != original["pane_id"])):
            try:
                if isinstance(exiting_source, RetainedRestartPane):
                    completed = expectation.expected_launch(projected) if expectation is not None else projected
                    cleanup = ReplacedRestartPane(exiting_source, client, path,
                                                  pane_launch.resume_attempt(path, result.pane),
                                                  names.resume_proof(original, completed))
                    if not cleanup.finish():
                        if isinstance(resume_checks, DirectorResumeChecks):
                            resume_checks.replaced_panes.append(cleanup)
                        else:
                            DirectorResumeChecks(replaced_panes=[cleanup]).report()
                elif (isinstance(source_pane, pane_launch.ResumeSourceAbsent)
                        or not pane_holds_other_work(source_client, source_pane.pane, str(row.current_session))):
                    completed = expectation.expected_launch(projected) if expectation is not None else projected
                    pane_launch.finish_restore(publication.path, original,
                                               pane_launch.resume_attempt(path, result.pane),
                                               names.resume_proof(original, completed), close=client.close_tab_confirmed,
                                               destination=path, close_source=source_client.close_tab_confirmed,
                                               source_pane=source_pane)
            except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                _anomaly(row, error)
        return finish_start(result.pane, check, identity=str(row.current_session), kind=kind)


@dataclass(frozen=True)
class RowPanesUnreadable:
    reason: str


def _read_row_panes(rows: list[staff.StaffRow], client: herdr.Herdr, *, strict: bool
                    ) -> list[tuple[staff.StaffRow, str]] | RowPanesUnreadable:
    try:
        entries = pane_record.read_strict(client.session) if strict else pane_record.read(client.session)
        record = staff.initial_snapshot()
        record = staff.StaffSnapshot((*record.rows, *(row for row in rows if record.by_id(row.id) is None)))
        with herdr.pane_evidence_run():
            panes = [dict(pane) for pane in client.panes()]
            evidence = pane_launch.NativePaneEvidence(panes, client.scan_row_panes(record, panes))
            found: list[tuple[staff.StaffRow, str]] = []
            for row in rows:
                reference = pane_launch.StaffLaunchReference(row.id)
                newest = max((entry for entry in entries.values() if pane_launch.launch_reference(entry, record) == reference),
                             key=lambda entry: entry["written_at"], default=None)
                retained = {newest["pane_id"]: newest} if newest is not None else {}
                found.extend((row, str(pane["pane_id"])) for pane in pane_launch.reference_panes(
                    reference, record, client, retained, evidence=evidence, strict_retained_reads=strict))
        return found
    except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        return RowPanesUnreadable(_error_reason(error))


def read_row_panes(rows: list[staff.StaffRow], client: herdr.Herdr) -> list[tuple[staff.StaffRow, str]] | RowPanesUnreadable:
    return _read_row_panes(rows, client, strict=True)


def row_panes(rows: list[staff.StaffRow], client: herdr.Herdr) -> list[tuple[staff.StaffRow, str]]:
    result = _read_row_panes(rows, client, strict=False)
    if isinstance(result, RowPanesUnreadable):
        print(f"restart: layout anomaly: {result.reason}", file=sys.stderr)
        return []
    return result


@dataclass(frozen=True)
class CompleteLiveRows:
    rows: list[staff.StaffRow]


@dataclass(frozen=True)
class PartialLiveRows:
    rows: list[staff.StaffRow]
    registry_discovery_failed: bool = False


def _read_live_members(rows: Iterable[staff.StaffRow], record: staff.StaffSnapshot, *,
                 resolver: session_staff.RowResolver | None = None,
                 codex: herdr.CodexConversations | None = None,
                 account: AllRestartAccounts | accounts.AccountSelection = ALL_RESTART_ACCOUNTS
                 ) -> CompleteLiveRows | PartialLiveRows:
    """Read only the supplied rows and return their live local conversations."""
    from scripts.agents import remote

    selected: list[staff.StaffRow] = []
    complete = True
    shared_unknown = 0
    hosted = {session.thread_id: read.owner.home
              for read in codex_daemon.read_daemons(os.environ)
              if not isinstance(read.sessions, codex_daemon.DaemonUnreadable)
              for session in read.sessions} if not isinstance(account, AllRestartAccounts) else {}
    resolver = session_staff.RowResolver(record) if resolver is None else resolver
    bulk = _BULK_REPORT.get()
    named = bulk if bulk is not None and bulk.named_restart else None
    for row in rows:
        if row.awaits_legacy_removal:
            continue
        try:
            machine, _folder = shutdown_record.row_folder(row, record, resolver=resolver)
            if machine != remote.local_machine():
                if named is not None:
                    named.named_target(row, NamedSessionState.REMOTE, f"The session is on {machine}")
                continue
            if codex is None:
                observed = herdr.read_conversation(str(row.current_session), "claude")
                if not isinstance(observed, herdr.LiveConversation):
                    codex = herdr.codex_conversations()
                    herdr.codex_notes(codex)
                    observed = herdr.read_conversation(str(row.current_session), codex=codex)
            else:
                observed = herdr.read_conversation(str(row.current_session), codex=codex)
            if isinstance(observed, herdr.LiveConversation):
                if (isinstance(account, AllRestartAccounts)
                        or any(account_matches(observed.kind, pane_reader.process_environment(pid), account)
                               for pid in observed.pids)
                        or not observed.pids and observed.kind == "codex"
                        and isinstance(account, accounts.CodexWorkersAccount)
                        and (home := hosted.get(str(row.current_session))) is not None
                        and home.resolve() == account.home.resolve()):
                    selected.append(row)
                    if named is not None:
                        named.named_target(row, NamedSessionState.LOCAL)
                elif named is not None:
                    unknown = not observed.pids and (observed.kind == "claude" or str(row.current_session) not in hosted)
                    reason = "The account is unknown" if unknown else "The session runs on another account"
                    named.discovery[row.id] = NamedSessionState.EXCLUDED
                    owner = record.parent_of(row) if base_kind(row.kind) == "worker" else None
                    named.targets[row.id] = f"{owner.name} / {row.name}" if owner is not None else row.name
                    named.failure(row.id, row.name, f"{reason}, so this command did not restart it")
                elif base_kind(row.kind) == "worker" and not observed.pids and (
                        observed.kind == "claude" or str(row.current_session) not in hosted):
                    print(f"{row.name}: left alone; account unknown")
            elif isinstance(observed, herdr.StoppedConversation):
                if named is not None:
                    named.stopped_target(row, record, resolver)
            else:
                if named is not None:
                    named.named_target(row, NamedSessionState.UNKNOWN)
                complete = False
                if (report := _BULK_REPORT.get()) is not None:
                    report.track(row, record)
                    report.failure(row.id, row.name, observed.reason)
                if observed.shared_codex:
                    shared_unknown += 1
                if not observed.shared_codex or os.environ.get("SHUTDOWN_DETAIL") == "1":
                    herdr.conversation_note(observed)
        except (OSError, ValueError) as error:
            complete = False
            if (report := _BULK_REPORT.get()) is not None:
                report.track(row, record)
                if named is not None:
                    named.named_target(row, NamedSessionState.UNKNOWN)
            _anomaly(row, error)
    if shared_unknown:
        print(f"anomaly: {shared_unknown} rows not proved live or stopped (shared cause above); not blocking", file=sys.stderr)
    return CompleteLiveRows(selected) if complete else PartialLiveRows(selected)


def live_members(rows: Iterable[staff.StaffRow], record: staff.StaffSnapshot, *,
                 resolver: session_staff.RowResolver | None = None,
                 codex: herdr.CodexConversations | None = None,
                 account: AllRestartAccounts | accounts.AccountSelection = ALL_RESTART_ACCOUNTS) -> list[staff.StaffRow]:
    """Return proved live members for callers that do not replace restart records."""
    return _read_live_members(rows, record, resolver=resolver, codex=codex, account=account).rows


def _codex_conversations(client: herdr.Herdr) -> PaneConversations:
    """Read panes once for native Codex identities and report names."""
    live: dict[str, tuple[int, ...]] = {}
    names: dict[str, str] = {}
    live_panes: set[str] = set()
    resolved_tabs: set[str] = set()
    report = _BULK_REPORT.get()
    checking_reboot = report if report is not None and report.reboot and report.command == "agents stop --all" else None
    try:
        panes = client.listed("pane")
    except (OSError, ValueError, herdr_types.HerdrFailure) as error:
        if checking_reboot is not None:
            stopped = False
            with suppress(OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError):
                stopped = "status: stopped" in client.run("status", "server").splitlines()
            if not stopped:
                _discovery_anomaly(f"Could not check the Herdr panes. {_error_reason(error)}")
        return PaneConversations(herdr.codex_conversations(), names)
    try:
        tabs = {pane_reader.json_text(tab.get("tab_id"), "tab id"):
                pane_reader.json_text(tab.get("label") or "", "tab label") for tab in client.listed("tab")}
    except (OSError, ValueError, herdr_types.HerdrFailure):
        tabs = {}
    for pane in panes:
        display = "Herdr pane"
        try:
            pane_id = pane_reader.json_text(pane.get("pane_id"), "pane id")
            display = f"Herdr pane {pane_id}"
            tab_name = tabs.get(str(pane.get("tab_id", "")), "")
            label = pane_reader.json_text(pane.get("label") or "", "pane label")
            display = f"{tab_name} {label} ({pane_id})".strip()
            if checking_reboot is not None:
                info = client.result("pane", "process-info", "--pane", pane_id).get("process_info")
                owner = herdr.foreground_pane_conversation(info, pane)
                if isinstance(owner, pane_launch.ProvedPaneConversation):
                    names[owner.identity] = display
                    live_panes.add(owner.identity)
                    if owner.kind == "codex":
                        live[owner.identity] = ()
                        resolved_tabs.add(f"{tab_name} (Codex thread unknown)")
                continue
            if pane.get("agent") != "codex":
                if pane.get("agent") == "claude" and (identity := pane_reader.pane_session(pane)):
                    names[identity] = display
                continue
            info = pane_reader.json_object(client.result("pane", "process-info", "--pane", pane_id).get("process_info"),
                                     "native pane processes")
            identity = herdr.pane_native_process(info, "codex", pane).current_identity
            live[identity] = ()
            names[identity] = display
            resolved_tabs.add(f"{tab_name} (Codex thread unknown)")
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            if checking_reboot is not None:
                checking_reboot.issues[display] = FollowUp(display,
                    f"Could not identify the session in this pane. {_error_reason(error)}",
                    "Nate checks which session uses this pane and runs agents reboot again.", operator=True)
    observed = herdr.codex_conversations()
    return PaneConversations(herdr.CodexConversations(
        {**live, **observed.live}, tuple(reason for reason in observed.unknown if reason not in resolved_tabs)),
        names, frozenset(live_panes))


@herdr.observation_snapshot()
def live_rows(record: staff.StaffSnapshot, client: herdr.Herdr, *, save_tabs: bool = False,
              resolver: session_staff.RowResolver | None = None,
              account: AllRestartAccounts | accounts.AccountSelection = ALL_RESTART_ACCOUNTS,
              observed: RestartObservations | None = None,
              selection: SelectedRestartRows | AllRestartRows = AllRestartRows.CURRENT
              ) -> CompleteLiveRows | PartialLiveRows:
    from scripts.herdr.worker_panes import UncertainWorker, ProcessUnknownWorker

    observed = _observations(record, client) if observed is None else observed
    resolver = session_staff.RowResolver(record) if resolver is None else resolver
    codex = observed.codex
    report = _BULK_REPORT.get()
    reboot = report is not None and report.reboot
    candidates: dict[str, str] = {}
    rows = [row for row in record.rows if not isinstance(selection, SelectedRestartRows) or row.id in selection.ids]
    with ExitStack() as selection_scope:
        if isinstance(selection, AllRestartRows):
            try:
                registry = session_records.read_registry()
            except (OSError, ValueError) as error:
                _discovery_anomaly(f"session registry discovery failed: {error}")
                return PartialLiveRows([], registry_discovery_failed=True)
            if registry.unreadable:
                _discovery_anomaly(session_records.registry_unreadable_reason(registry.unreadable))
                return PartialLiveRows([], registry_discovery_failed=True)
            running = session_records.enumerate_running_sessions(registry=registry)
            if isinstance(running, session_records.RunningSessionDiscoveryFailed):
                _discovery_anomaly(running.reason)
                return PartialLiveRows([], registry_discovery_failed=True)
            _ = selection_scope.enter_context(session_records.use_registry_for_liveness(registry))
            candidates = {session["sessionId"]: (session["name"] or session["sessionId"]) +
                (f" in {folder}" if (folder := session.get("cwd")) else "") for session in running.records}
            threads = (codex.live.keys() if reboot else
                       herdr.running_codex_threads(thread_host=herdr.codex_managed_daemon, codex=codex))
            for identity in threads:
                _ = candidates.setdefault(identity, identity)
            if not reboot:
                owned = {row.current_session for row in record.rows}
                for identity in sorted(candidates.keys() - owned):
                    if isinstance(herdr.read_conversation(identity, codex=codex), herdr.LiveConversation):
                        name = " ".join(observed.pane_names.get(identity, candidates[identity]).splitlines())
                        if report is not None:
                            report.issues[f"unassigned:{identity}"] = FollowUp(name, "The live session has no staff row",
                                "Nate checks who owns this session.", operator=True)
                        else:
                            print(f"{name}: restart anomaly: unassigned live session", file=sys.stderr)
            owners = [row for row in record.rows if row.id in observed.pane_owners]
            observations = worker_panes.observe_parents(owners, record) if owners else {}
        else:
            parents = {parent.id for row in rows if base_kind(row.kind) == "worker"
                       and (parent := record.parent_of(row)) is not None}
            owners = [row for row in record.rows if row.id in parents]
            observations = worker_panes.observe_parents(
                owners, record, selection=worker_panes.SelectedWorkerRows(selection.ids)) if owners else {}
        workers = {state.row.id: state for states in observations.values() for state in states}
        active_workers = [state.row for state in workers.values()
                          if not isinstance(state, (worker_panes.ClosedWorker, worker_panes.StoppedWorker))]
        candidates_rows = [row for row in rows if row.id not in workers]
        if not isinstance(account, AllRestartAccounts):
            candidates_rows.extend(active_workers)
        reading = _read_live_members(candidates_rows, record, resolver=resolver, codex=codex, account=account)
        complete = isinstance(reading, CompleteLiveRows) and not any(
            isinstance(state, (UncertainWorker, ProcessUnknownWorker))
            for state in workers.values())
        if report is not None:
            for state in workers.values():
                if report.named_restart:
                    if isinstance(state, (UncertainWorker, ProcessUnknownWorker)):
                        report.named_target(state.row, NamedSessionState.UNKNOWN)
                    elif isinstance(state, (worker_panes.ClosedWorker, worker_panes.StoppedWorker)):
                        report.stopped_target(state.row, record, resolver)
                    elif isinstance(account, AllRestartAccounts):
                        report.named_target(state.row, NamedSessionState.LOCAL)
                if isinstance(state, (UncertainWorker, ProcessUnknownWorker)) and state.row.id not in report.issues:
                    report.track(state.row, record)
                    report.failure(state.row.id, state.row.name, state.reason)
        selected = reading.rows
        if isinstance(account, AllRestartAccounts):
            selected.extend(active_workers)
        positions = {row.id: index for index, row in enumerate(record.rows)}
        selected.sort(key=lambda row: positions[row.id])
    if report is not None and reboot:
        identified = {row.current_session for row in selected}
        for identity in sorted((observed.live_panes | candidates.keys()) - identified):
            name = observed.pane_names.get(identity, candidates.get(identity, identity))
            report.issues[f"unassigned:{identity}"] = FollowUp(name,
                "Could not match the live session to a staff row that reboot can save",
                "Nate checks the staff row for this session and runs agents reboot again.", operator=True)
        if not report.issues:
            for reason in dict.fromkeys(codex.unknown):
                report.issues[reason] = FollowUp("Codex", reason,
                    "Nate checks the session identity and runs agents reboot again.", operator=True)
    if save_tabs and (selected or not reboot):
        try:
            if reboot:
                client.record_layout()
            else:
                client.save_layout()
        except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
            print(f"restart: layout anomaly: {str(error).splitlines()[0]}", file=sys.stderr)
            if reboot:
                _discovery_anomaly(f"Could not save the Herdr layout. {_error_reason(error)}")
        for row, pane in row_panes(selected, client):
            try:
                client.remember_row_tab(str(row.id), pane)
            except (OSError, ValueError, herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
                _anomaly(row, error)
    return CompleteLiveRows(selected) if complete else PartialLiveRows(selected)


def prune_live_rows(reading: CompleteLiveRows | PartialLiveRows, *,
                    command: BulkCommand | None = None) -> None:
    """Prune recorded live rows after a complete read and a locked liveness check."""
    if isinstance(reading, PartialLiveRows):
        print("restart: partial liveness read; existing restart rows retained", file=sys.stderr)
        return
    saved = set(shutdown_record.read())
    for row in reading.rows:
        if base_kind(row.kind) == "worker" or str(row.id) not in saved:
            continue
        try:
            with staff.row_operation(str(row.id)):
                current = staff.initial_snapshot().by_id(row.id)
                if current is None:
                    continue
                observed = herdr.read_conversation(str(current.current_session))
                if isinstance(observed, herdr.LiveConversation):
                    shutdown_record.remove_started([str(row.id)])
                elif isinstance(observed, herdr.UnknownConversation):
                    _anomaly(row, observed.reason)
        except shutdown_record.RecordBusy as error:
            _report_record_busy(row.id, row.name, error, (command or BulkCommand("held-sessions")).retry())
        except (OSError, ValueError, staff.StaffRefused) as error:
            _anomaly(row, error)


def _after_unconfirmed_stop(row: staff.StaffRow, before: herdr.CodexConversations
                            ) -> herdr.LiveConversation | herdr.StoppedConversation | herdr.UnknownConversation:
    identity = str(row.current_session)
    kind, _environment, _arguments = session_launch(identity, row.name)
    if kind == "claude":
        return herdr.read_conversation(identity, kind)
    pids = before.live.get(identity, ())
    if not pids:
        return herdr.UnknownConversation(f"{identity}: the unconfirmed stop has no target pid")
    live: list[int] = []
    unknown: list[str] = []
    for pid in pids:
        try:
            place = pane_reader.herdr_place_of(pid)
            if isinstance(place, herdr.HerdrPlace):
                herdr.forget_pane_evidence(place.session, place.pane)
            process = pane_reader.native_process(pid, kind)
            if process.current_identity != identity:
                raise ValueError(f"pid {pid}: current conversation differs; original generation is unknown")
            state = sessions.process_liveness(pid, process.started)
            if isinstance(state, sessions.LiveSessionProcess):
                live.append(pid)
            elif isinstance(state, sessions.SessionLivenessUnknown):
                raise OSError(state.reason)
            else:
                place = pane_reader.herdr_place_of(pid)
                if isinstance(place, herdr.HerdrPlace):
                    herdr.forget_pane_evidence(place.session, place.pane)
                current = pane_reader.native_process(pid, kind)
                if current.started != process.started and current.current_identity != identity:
                    continue
                raise ValueError(f"pid {pid}: generation changed without proof that the target exited")
        except (OSError, ValueError, herdr_types.HerdrFailure) as error:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                continue
            except OSError:
                pass
            unknown.append(str(error))
    if live:
        return herdr.LiveConversation("codex", tuple(live))
    if unknown:
        return herdr.UnknownConversation(unknown[0])
    current = herdr.read_conversation(identity, kind)
    if isinstance(current, herdr.LiveConversation) and not current.pids:
        return herdr.UnknownConversation(worker_lifecycle.CODEX_HELD)
    return current


class AfterStop(Enum):
    RESTART = "resume the selected rows"
    KEEP_STOPPED = "keep the selected rows for the next restart"


def _detach_stop(command: BulkCommand, selected: list[staff.StaffRow], record: staff.StaffSnapshot, *,
                 stop_ids: frozenset[staff.StaffId]) -> int:
    report = _BULK_REPORT.get()
    if report is None:
        return run_command(lambda: _detach_stop(command, selected, record, stop_ids=stop_ids), command)
    for row in selected:
        report.track(row, record)

    stream = report.log_stream
    if stream is None:
        step = report.log_repair_step()
        detail = _error_reason(report.log_error) if report.log_error is not None else "The log is unavailable"
        reason = f"Could not write the log. {detail}"
        for key, issue in report.issues.items():
            if issue.operator and issue.step == f"Nate runs {report.retry} again.":
                report.issues[key] = replace(issue, step=step)
    else:
        launch_error: Exception | None = None
        try:
            if command.verb == "restart":
                report.restart_plan = DetachedRestartPlan(stop_ids, tuple(row.id for row in selected if row.id not in stop_ids))
                arguments = command.arguments()
            else:
                arguments = replace(command, only=tuple(str(row.id) for row in selected)).arguments()
            _ = stop_resume.detach([*arguments, "--parent-report", report.detach_data()], "restart",
                                   program=Path(__file__).resolve(), log=report.log, log_fd=stream.fileno())
        except Exception as error:
            launch_error = error
        try:
            claimed = _claim_log(report.log)
        except Exception as error:
            owner = _log_claim_pid(report.log)
            if owner is not None and owner != os.getpid():
                report.writer = LogWriter.CHILD
                return 0
            detail = f"Could not claim the log. {_error_reason(error)}"
            if owner == os.getpid():
                reason = f"The launcher could not start the detached command. {detail}"
                step = _plain_terminal_step(report.retry)
            else:
                report.writer = LogWriter.UNKNOWN
                reason = detail
                step = UNKNOWN_ERROR_STEP
        else:
            if not claimed:
                report.writer = LogWriter.CHILD
                return 0
            detail = (_launch_failure_reason(launch_error) if launch_error is not None else
                      "The detached process did not claim the log")
            reason = f"The launcher could not start the detached command. {detail}"
            step = _plain_terminal_step(report.retry)

    for row in selected:
        report.issues[row.id] = FollowUp(report.targets[row.id], reason, step, operator=True)
    return 2


class RestartOneExit(IntEnum):
    RESTARTED = 0
    FAILED = 1
    BUSY = 2


def _restart_one(reference: str, why: str) -> str:
    from scripts.agents import remote
    from scripts.herdr import worker_panes

    member = staff.native_id(reference)
    shutdown_settings = conf.read("shutdown")
    record_wait = shutdown_settings.number("restart_record_lock_seconds")
    base = time.monotonic() + shutdown_settings.number("start_seconds") + record_wait
    stop_grace = shutdown_settings.whole("stop_grace_seconds")
    kill_grace = shutdown_settings.whole("kill_grace_seconds")
    # Reserve the longest stop until the foreground process proves its identity.
    deadline = base + worker_lifecycle.stop_budget(stop_grace, kill_grace, daemon_client=True)
    with (operation_deadline.within(deadline), herdr.reboot_lock(), ExitStack() as locks,
          shutdown_record.active_operation(record_lock_seconds=record_wait) as operation):
        record = staff.initial_snapshot()
        row = record.rows_by_id.get(member)
        if row is None:
            raise ValueError("The staff id has no active row")
        if isinstance(row.job_binding, staff.DocumentJobBinding):
            raise ValueError("The staff id belongs to a document job")
        if isinstance(row.exited, staff.Exited):
            raise ValueError("The session has an exit hold")
        if base_kind(row.kind) == "worker":
            parent = record.parent_of(row)
            if parent is None:
                raise ValueError("The worker has no director")
            held = locks.enter_context(worker_panes.worker_lock(parent.id, staff.WorkerName.parse(row.name)))
            if isinstance(held, worker_panes.Kept):
                raise herdr.IdleRestartBecameBusy(held.blocker)
            if not held.owns(row):
                raise OSError("The worker binding changed")
        locks.enter_context(staff.slot_operation(member, row.name))
        record = staff.initial_snapshot()
        if record.rows_by_id.get(member) != row:
            raise OSError("The staff row changed before restart")
        identity = str(row.current_session)
        # Share pane replies until the signal. Process checks always read current state.
        observations = locks.enter_context(ExitStack())
        observations.enter_context(herdr.process_action())
        observations.enter_context(herdr.observation_snapshot())
        live = herdr.read_conversation(identity)
        if isinstance(live, herdr.UnknownConversation):
            raise OSError(live.reason)
        if isinstance(live, herdr.StoppedConversation):
            raise OSError(f"The session has no unique live process. Run agents resume {staff.command_reference(row)}")
        if len(live.pids) != 1:
            raise OSError("The session has no unique live process")
        pid = live.pids[0]
        place = pane_reader.herdr_place_of(pid)
        if not isinstance(place, herdr.HerdrPlace):
            raise OSError("The process has no proved Herdr pane")
        client = herdr.Herdr(place.session)
        terminal = client.command_terminal(place.pane)
        foreground = client.foreground_launch(place.pane, live.kind)
        if foreground.pid != pid or foreground.process.current_identity != identity:
            raise OSError("The pane runs another process or conversation")
        budget = worker_lifecycle.stop_budget(stop_grace, kill_grace,
            daemon_client=isinstance(foreground.process.identity, codex_daemon.DaemonThread))
        locks.enter_context(operation_deadline.within(base + budget))
        source = herdr.IdleRestartSource(client, place.pane, terminal, identity, live.kind, pid,
                                         foreground.process.started, observations.close)
        source.check_idle()

        @cache
        def observe_start() -> None:
            # A timeout can return the launch to the readiness loop.
            observations.enter_context(herdr.process_action())
            observations.enter_context(herdr.observation_snapshot(fresh_panes=(place,)))

        destination = herdr.ScopedRestartPane.for_agent(place.pane, terminal, identity, why, observe_start)
        opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt | PausedRestartNotice = NO_RESTART_MESSAGE
        if base_kind(row.kind) in ("unit", "showrunner"):
            opening = (PausedRestartNotice(why, row.paused) if isinstance(row.paused, staff.Paused) else
                       herdr.OpeningPrompt(resume_message.resume_message(why, workers=resume_message.worker_mode())))
        launch_row = replace(row, launch_folder=staff.SessionLaunchFolder(remote.local_machine(), Path(foreground.cwd)))
        launch_record = replace(record, rows=tuple(launch_row if item.id == row.id else item for item in record.rows))
        pane = start_row(launch_row, launch_record, client, worker_scope=WorkerRestartScope.SELECTED_ROWS, opening=opening,
                         success_report=RestartSuccessReport.CALLER,
                         idle_restart=IdleAgentRestart(source, destination, foreground, operation))
        if pane != place.pane:
            raise OSError("Restart did not confirm the source pane")
        shutdown_record.remove_started([member])
        return f"{row.name} resumed in {pane}. {why}"


def restart_one(reference: str, why: str) -> RestartOneExit:
    """Print one result for the local resource caller."""
    code = RestartOneExit.RESTARTED
    why = " ".join("".join(char if char.isprintable() else " " for char in why).split())
    try:
        if not why:
            raise ValueError("Supply a reason with --why")
        with (worker_lifecycle.show_stop_progress(sys.stderr),
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())):
            detail = _restart_one(reference, why)
    except (herdr.IdleRestartBecameBusy, staff.StaffSlotBusy, herdr.RebootLockBusy) as error:
        code, detail = RestartOneExit.BUSY, _error_reason(error)
    except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound, UnknownAccountName, UnreadableAccount,
            herdr_types.HerdrFailure, subprocess.SubprocessError) as error:
        code, detail = RestartOneExit.FAILED, _error_reason(error)
    status = "refused (busy)" if code is RestartOneExit.BUSY else code.name.lower()
    print(f"{status}: {' '.join(detail.split())}")
    return code


def stop_all(*, dry_run: bool = False, only: tuple[str, ...] = (),
             account: AllRestartAccounts | accounts.AccountSelection = ALL_RESTART_ACCOUNTS) -> int:
    return restart(stop_all=True, dry_run=dry_run, only=only, account=account, after_stop=AfterStop.KEEP_STOPPED)


def restart(*, stop_all: bool = False, dry_run: bool = False, only: tuple[str, ...] = (),
            account: AllRestartAccounts | accounts.AccountSelection = ALL_RESTART_ACCOUNTS,
            after_stop: AfterStop = AfterStop.RESTART,
            why: str = DEFAULT_RESTART_CAUSE) -> int:
    activity = (nullcontext() if dry_run else shutdown_record.active_operation(
        record_lock_seconds=shutdown_record.record_lock_seconds()))
    with activity as operation, ExitStack() as pane_evidence:
        _ = pane_evidence.enter_context(herdr.pane_evidence_run())
        return _restart(pane_evidence, operation, stop_all=stop_all, dry_run=dry_run, only=only, account=account,
                        after_stop=after_stop, why=why)


def _restart(pane_evidence: ExitStack, operation: shutdown_record.RestartActivity | None, *,
             stop_all: bool, dry_run: bool, only: tuple[str, ...],
             account: AllRestartAccounts | accounts.AccountSelection, after_stop: AfterStop, why: str) -> int:
    report = _BULK_REPORT.get()
    command = BulkCommand("stop" if after_stop is AfterStop.KEEP_STOPPED else "restart",
                          account=None if isinstance(account, AllRestartAccounts) else account.label,
                          all_rows=stop_all, only=only, why=why, dry_run=dry_run)
    if report is not None:
        report.named_restart = bool(only) and after_stop is AfterStop.RESTART and report.reports_restart
    retry = report.retry if report is not None else command.retry()
    plan = report.restart_plan if report is not None else RestartPlanSource.DISCOVER

    def stop_requested() -> bool:
        return report is not None and report.stop_signal is not None

    if report is not None and report.stop_signal is not None:
        report.mark_not_started(report.targets, report.retry)
        return 0
    upkeep_blocked: dict[staff.StaffId, tuple[staff.StaffRow, staff.UpkeepRowBusy]] = {}
    try:
        record = staff.initial_snapshot()
        if report is not None and report.fixed_targets is not None:
            report.rows.update((row.id, row) for row in record.rows if row.id in report.fixed_targets)
        if stop_all and only and not isinstance(plan, DetachedRestartPlan):
            only = tuple(str(row.id) if (row := record.by_member_reference(reference)) is not None else reference
                         for reference in only)
        if stop_all and not dry_run:
            deadline = time.monotonic() + conf.read("shutdown").number("upkeep_row_wait_seconds")
            for row in record.find(kind="producer"):
                if isinstance(plan, DetachedRestartPlan) and row.id not in plan.stop_ids and row.id not in plan.saved_ids:
                    continue
                if not isinstance(plan, DetachedRestartPlan) and only and row.id not in only:
                    continue
                try:
                    staff.wait_for_upkeep_row(row, deadline)
                except staff.UpkeepRowBusy as error:
                    upkeep_blocked[row.id] = row, error
            record = staff.initial_snapshot()
        selection: SelectedRestartRows | AllRestartRows = AllRestartRows.CURRENT
        if isinstance(plan, DetachedRestartPlan):
            selection = SelectedRestartRows(plan.stop_ids)
        elif stop_all and only:
            requested: set[staff.StaffId] = set()
            for reference in only:
                row = record.rows_by_id.get(staff.StaffId(reference))
                if row is not None and not row.awaits_legacy_removal:
                    requested.add(row.id)
                elif report is not None and report.named_restart:
                    report.discovery[reference] = NamedSessionState.MISSING
                    report.targets[reference] = reference
                    report.failure(reference, reference, "No staff row has this ID")
            selection = SelectedRestartRows(frozenset(requested))
    except (OSError, ValueError, staff.StaffRefused) as error:
        if _DETACHED_CHILD.get():
            raise OSError(f"Could not read the staff record. {_error_reason(error)}") from error
        _discovery_anomaly(f"Could not prepare staff discovery: {_error_reason(error)}")
        return 0
    preview = report.preview.append if report is not None else print
    with herdr.observation_snapshot():
        resolver = session_staff.RowResolver(record)
        client = herdr.Herdr(herdr.shared_session())
        observed = _observations(record, client)
        selected: list[staff.StaffRow] = []
        reading: CompleteLiveRows | PartialLiveRows = CompleteLiveRows([])
        if stop_all:
            reading = live_rows(record, client, save_tabs=not dry_run, resolver=resolver, account=account,
                                observed=observed, selection=selection)
            if isinstance(reading, PartialLiveRows) and reading.registry_discovery_failed:
                return 1
            selected = [row for row in reading.rows if row.id not in upkeep_blocked
                        and (not isinstance(plan, DetachedRestartPlan) or row.id in plan.stop_ids)]
            if upkeep_blocked:
                reading = PartialLiveRows(selected)
                for identity, (before, error) in upkeep_blocked.items():
                    row = record.by_id(identity) or before
                    if report is not None:
                        report.track(row, record)
                    _anomaly(row, error, retry=retry)
        stop_ids = frozenset(row.id for row in selected)
        select_only = bool(only) and not stop_all
        pending_ids = (list(map(str, plan.saved_ids)) if isinstance(plan, DetachedRestartPlan) else
                       [] if after_stop == AfterStop.KEEP_STOPPED else
                       list(only) if select_only else
                       [] if stop_all and (only or not isinstance(account, AllRestartAccounts)) else shutdown_record.read())
        if dry_run and not select_only and not stop_all and isinstance(account, AllRestartAccounts):
            if report is None:
                path = shutdown_record.record_path()
                saved_at = time.strftime("%H:%M", time.localtime(path.stat().st_mtime)) if path.exists() else "unknown"
                print(f"restart record: {len(pending_ids)} rows saved at {saved_at}")
            shown = live_rows(record, client, resolver=resolver, observed=observed)
            if isinstance(shown, PartialLiveRows) and shown.registry_discovery_failed:
                return 1
            for row in shown.rows:
                if str(row.id) not in pending_ids:
                    preview(f"{row.name}: live, not in the restart record")
        saved_ids: set[str] | None = None
        for reference in pending_ids:
            identity = staff.StaffId(reference)
            row = record.rows_by_id.get(identity)
            retired = row is None and record.by_id(identity) is not None
            if select_only and row is None and not retired:
                if saved_ids is None:
                    saved_ids = set(shutdown_record.read())
                # A saved ID takes precedence over a name or conversation reference.
                if reference not in saved_ids:
                    row = record.by_current_session(reference)
                    if row is None:
                        matches = [item for item in record.find() if item.name == reference]
                        row = matches[0] if len(matches) == 1 else None
                    if row is None:
                        if report is not None:
                            report.issues[reference] = FollowUp(reference, "The staff row is unknown or ambiguous",
                                "Nate selects a staff row ID.", operator=True)
                        print(f"{reference}: unknown or ambiguous staff row", file=sys.stderr)
                        continue
            if row is None:
                reason = "the producer is retired" if retired else "no staff row"
            else:
                reason = None if select_only else leaves_record(row, record, runs=observed.runs)
            if row is None or reason is not None:
                name = reference if row is None else row.name
                if not dry_run:
                    try:
                        shutdown_record.forget([reference])
                    except shutdown_record.RecordBusy as error:
                        _report_record_busy(reference, name, error, retry)
                        continue
                if report is not None:
                    report.issues[reference] = FollowUp(name, reason or "No staff row",
                        "The restart entry can be removed." if dry_run else "Restart removed the entry.")
                print(f"{' '.join(name.split())}: restart anomaly: {reason}; "
                      + ("would leave the restart record" if dry_run else "removed from the restart record"), file=sys.stderr)
                continue
            if not isinstance(account, AllRestartAccounts):
                try:
                    kind, environment, _arguments = session_launch(str(row.current_session), row.name)
                    if not account_matches(kind, environment, account):
                        continue
                except (OSError, ValueError) as error:
                    _anomaly(row, error)
                    continue
            if row not in selected and row.id not in upkeep_blocked:
                selected.append(row)
        if dry_run:
            positions = {tab["staff_id"]: f"workspace {space['name']}, tab {index} ({record.rows_by_id[staff.StaffId(tab['staff_id'])].name})"
                         for space in herdr.saved_layout(client.session)["workspaces"]
                         for index, tab in enumerate(space["tabs"], 1) if staff.StaffId(tab["staff_id"]) in record.rows_by_id}
            visible = row_panes(list(record.rows) if stop_all and not only and isinstance(account, AllRestartAccounts) else selected, client)
            for row, pane in visible:
                if row not in selected:
                    continue
                try:
                    workspace, index, position = client.pane_tab(pane)
                    del position
                    positions[str(row.id)] = f"workspace {workspace}, tab {index} ({row.name})"
                except (OSError, ValueError, herdr_types.HerdrFailure) as error:
                    _anomaly(row, error)
            for row in selected:
                if report is not None:
                    report.track(row, record)
                action = "; would stop and save" if after_stop == AfterStop.KEEP_STOPPED else ""
                preview(f"{row.name}: {row.id}, {row.kind}, {positions.get(str(row.id), 'no tab')}{action}")
            for row in {row.id: row for row, _pane in visible if row not in selected}.values():
                preview(f"{row.name}: left alone; no proved local restart target")
            return 0
    if report is not None:
        for row in selected:
            report.track(row, record)
        if report.reboot and stop_all and (isinstance(reading, PartialLiveRows) or report.issues):
            return 1
        if report.fixed_targets is not None:
            missing = report.fixed_targets.difference(row.id for row in selected) - report.issues.keys()
            for key in missing:
                report.failure(key, report.targets[key], "The current live session list does not include this session")
    errors = (OSError, ValueError, staff.StaffRefused, herdr_types.HerdrFailure, subprocess.SubprocessError)
    ready: set[str] = set()
    worker_scope = (WorkerRestartScope.SELECTED_ROWS if only or not isinstance(account, AllRestartAccounts)
                    else WorkerRestartScope.FOLLOW_OWNER)
    exit_code = 0
    holders: dict[staff.StaffId, staff.StaffRow] = {}
    members_by_holder: dict[staff.StaffId, list[str]] = {}
    selected_ids = {row.id for row in selected}
    for row in selected:
        parent = record.parent_of(row) if base_kind(row.kind) == "worker" else None
        holder = (parent if worker_scope is WorkerRestartScope.FOLLOW_OWNER
                  and parent is not None and parent.id in selected_ids else row)
        holders[holder.id] = holder
        members_by_holder.setdefault(holder.id, []).append(str(row.id))

    resume_command = replace(command, verb="restart", all_rows=False)

    def resume_retry(members: Iterable[str]) -> str:
        return replace(resume_command, only=tuple(members)).retry()

    def defer_resume(identity: staff.StaffId) -> None:
        if report is not None:
            members = members_by_holder[identity]
            report.mark_not_started(members, resume_retry(members))

    def record_busy(holder: staff.StaffRow, error: shutdown_record.RecordBusy, *, resuming: bool = False) -> None:
        for member in members_by_holder[holder.id]:
            step_command = resume_retry([member]) if resuming else retry
            _report_record_busy(member, record.rows_by_id[staff.StaffId(member)].name, error, step_command)

    # Reboot saves every selected row before it can stop the server.
    leaving = {str(row.id) for row in selected if stop_all and not (report is not None and report.reboot)
               and leaves_record(row, record, runs=observed.runs) is not None}
    saved_by_holder = {holder: [member for member in members if member not in leaving]
                       for holder, members in members_by_holder.items()}
    callers = {os.environ.get("CLAUDE_CODE_SESSION_ID"), os.environ.get("CODEX_THREAD_ID")} - {None, ""}
    if stop_all and any(row.current_session in callers for row in selected):
        if report is not None and report.reboot:
            _discovery_anomaly("The stop includes the session that runs this reboot")
            return 1
        return _detach_stop(command, selected, record, stop_ids=stop_ids)
    lock_wait = conf.read("shutdown").number("upkeep_row_wait_seconds") if holders else 0
    from scripts.herdr.worker_panes import (
        CheckedRolePolicy, StartRefused, checked_role_policy, dispatch_role, use_checked_resume_policies,
    )

    worker_policies: dict[staff.StaffId, CheckedRolePolicy] = {}
    refused_workers: set[staff.StaffId] = set()

    def omit_refused_workers(refused: set[staff.StaffId]) -> None:
        for identity in refused:
            _ = holders.pop(identity, None)
        for holder in holders:
            members_by_holder[holder] = [member for member in members_by_holder[holder] if staff.StaffId(member) not in refused]
            saved_by_holder[holder] = [member for member in saved_by_holder[holder] if staff.StaffId(member) not in refused]

    if stop_all and after_stop is AfterStop.RESTART:
        for row in selected:
            if base_kind(row.kind) != "worker":
                continue
            policy = checked_role_policy(dispatch_role(row), member=row)
            if isinstance(policy, StartRefused):
                _anomaly(row, f"{policy.reason.value}: {policy.detail}")
                refused_workers.add(row.id)
            else:
                worker_policies[row.id] = policy
        omit_refused_workers(refused_workers)

    if report is not None and _DETACHED_CHILD.get() and stop_all:
        _record_stop_plan(report, (row for row in selected if row.id in stop_ids and row.id not in refused_workers))
    saved_before: set[str] = set()
    if stop_all and after_stop is AfterStop.KEEP_STOPPED and not only and isinstance(account, AllRestartAccounts):
        if report is not None and report.reboot:
            saved_before = set(shutdown_record.read())
        else:
            prune_live_rows(reading, command=replace(command, verb="held-sessions", all_rows=False))

    pre_stop_codex = observed.codex
    keep_running = (frozenset(row.id for row in record.rows if row.kind == "worker"
                             and (row.id not in worker_policies or row.id not in stop_ids))
                    if stop_all and after_stop is AfterStop.RESTART else frozenset[staff.StaffId]())
    unconfirmed: set[staff.StaffId] = set()
    unconfirmed_workers: set[staff.StaffId] = set()
    unreadable_stops: dict[staff.StaffId, str] = {}
    role_changes_by_holder: dict[staff.StaffId, set[staff.StaffId]] = {}

    def refuse_changed_worker_roles(members: list[str]) -> set[staff.StaffId]:
        checked = {identity: worker_policies[identity] for member in members
                   if (identity := staff.StaffId(member)) in worker_policies}
        changed: set[staff.StaffId] = set()
        if checked:
            current_record = staff.initial_snapshot()
            for identity, policy in checked.items():
                row = current_record.by_id(identity)
                if row is None or base_kind(row.kind) != "worker" or row.role != staff.KnownWorkerRole(policy.role):
                    changed.add(identity)
                    role = row.role.shown if row is not None and isinstance(row.role, staff.KnownWorkerRole) else "unavailable"
                    _anomaly(row or record.rows_by_id[identity],
                             f"worker role changed from {staff.shown_worker_role(policy.role)} to {role}; worker kept running")
        return changed

    def stop_holder(holder: staff.StaffRow, previous: Event, recorded: Event) -> tuple[bool, tuple[staff.StaffId, ...]] | None:
        began = time.monotonic()
        try:
            _ = previous.wait()
            if stop_requested():
                return None
            with ExitStack() as locks, staff.upkeep_lock_wait(lock_wait):
                _ = locks.enter_context(staff.row_operation(str(holder.id)))
                for member in members_by_holder[holder.id]:
                    if member != str(holder.id):
                        _ = locks.enter_context(staff.row_operation(member))
                changed = refuse_changed_worker_roles(members_by_holder[holder.id])
                if stop_requested():
                    return None
                if changed:
                    role_changes_by_holder[holder.id] = changed
                if holder.id in changed:
                    return True, ()
                if (after_stop is AfterStop.RESTART and base_kind(holder.kind) == "worker"
                        and holder.id in shutdown_record.read()):
                    saved_before.add(holder.id)
                shutdown_record.update(started=[], pending=[member for member in saved_by_holder[holder.id]
                                        if staff.StaffId(member) not in changed])
                recorded.set()
                previous_hold: staff.Paused | staff.Active | None = None
                if after_stop is AfterStop.KEEP_STOPPED and base_kind(holder.kind) == "producer":
                    try:
                        current = staff.initial_snapshot().rows_by_id.get(holder.id)
                        if current is None:
                            raise staff.StaffNotFound(holder.id)
                        if (base_kind(current.kind) != "producer" or current.current_session != holder.current_session
                                or current.worktree != holder.worktree):
                            raise ValueError("the producer changed before the stop")
                        if not isinstance(current.exited, staff.Exited):
                            _ = staff.exit(str(holder.id), "agents stop --all ran")
                            previous_hold = current.paused
                    except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound) as error:
                        _anomaly(holder, f"Could not save the exit hold. {_error_reason(error)}")
                        if holder.id not in saved_before:
                            shutdown_record.remove_started([str(holder.id)])
                        return False, ()
                workers: tuple[staff.StaffId, ...] = ()
                if worker_scope is WorkerRestartScope.FOLLOW_OWNER and base_kind(holder.kind) in ("unit", "showrunner"):
                    failures: dict[staff.StaffId, str] = {}
                    unresolved = stop_resume.stop_unit_workers(holder.id, record, codex=observed.codex,
                                                              keep_running=keep_running.union(changed), failures=failures)
                    if unresolved and holder.id in observed.pane_owners:
                        workers = tuple(child.id for child in record.children(holder.id, "worker")
                                        if child.id in selected_ids and (not failures or child.id in failures))
                        if report is not None and after_stop is AfterStop.KEEP_STOPPED:
                            for identity in workers:
                                row = record.rows_by_id[identity]
                                if identity not in report.issues and identity in failures:
                                    report.failure(identity, row.name, failures[identity])
                stopped = holder.id not in stop_ids or stop_row(holder, client, codex=observed.codex)
                if stopped and operation is not None and after_stop is AfterStop.RESTART:
                    operation.claim_rows([member for member in saved_by_holder[holder.id]
                                          if staff.StaffId(member) not in changed and staff.StaffId(member) not in workers])
                if not stopped and after_stop is AfterStop.KEEP_STOPPED and base_kind(holder.kind) != "worker":
                    if previous_hold is not None:
                        _ = staff.set_hold(str(holder.id), previous_hold)
                    if holder.id not in saved_before:
                        shutdown_record.remove_started([str(holder.id)])
                return stopped, workers
        finally:
            recorded.set()
            if report is not None:
                for member in members_by_holder[holder.id]:
                    if staff.StaffId(member) in stop_ids:
                        report.step_time(member, "stop", began)

    stop_failed = False
    stopping = {identity: holder for identity, holder in holders.items()
                if any(staff.StaffId(member) in stop_ids for member in members_by_holder[identity])}

    def record_stop(identity: staff.StaffId, future: Future[tuple[bool, tuple[staff.StaffId, ...]] | None]) -> None:
        nonlocal stop_failed
        holder = stopping[identity]
        try:
            result = future.result()
            if result is None:
                if report is not None:
                    report.mark_not_started(members_by_holder[identity], report.retry)
                return
            stopped, workers = result
            unconfirmed_workers.update(workers)
            if not stopped:
                unconfirmed.add(identity)
            if report is not None and after_stop is AfterStop.KEEP_STOPPED:
                unresolved = set(workers)
                if not stopped:
                    unresolved.add(identity)
                for member in members_by_holder[identity]:
                    if staff.StaffId(member) not in unresolved:
                        report.finish(member)
        except shutdown_record.RecordBusy as error:
            _ = holders.pop(identity, None)
            record_busy(holder, error)
        except staff.StaffRefused as error:
            _ = holders.pop(identity, None)
            _anomaly(holder, error, retry=retry)
            if report is not None:
                for member in members_by_holder[identity]:
                    if member != identity:
                        report.failure(member, report.targets[member], f"Could not lock all rows in {holder.name}")
        except errors as error:
            unconfirmed.add(identity)
            if identity in observed.pane_owners:
                unconfirmed_workers.update(child.id for child in record.children(identity, "worker")
                                           if child.id in selected_ids)
            _anomaly(holder, error)
        except BaseException as error:
            if report is None or not _DETACHED_CHILD.get():
                raise
            report.detached_row_failure(identity, error)
            stop_failed = True

    resume_checks = DirectorResumeChecks(worker_restores=WorkerRestoreReports(command=resume_command))
    targets_by_session = {str(row.current_session): row.id for row in selected}
    def record_startup(identity: str, step: str, elapsed: float) -> None:
        if report is not None:
            report.record_time(targets_by_session.get(identity, identity), step, elapsed)

    startup_batch = (herdr.RestartStartupBatch(conf.read("shutdown").whole("restart.start_parallel"), record_startup)
                     if holders and after_stop is AfterStop.RESTART else None)
    blocked_by_holder: dict[staff.StaffId, set[staff.StaffId]] = {}
    record_save_failures: dict[str, OSError | ValueError] = {}

    def report_record_save_failures(report: BulkReport | None) -> None:
        if report is None:
            return
        for member, error in record_save_failures.items():
            if isinstance(error, shutdown_record.RecordBusy):
                reason = str(error)
                step = _record_retry_step(resume_retry([member]), reason)
            else:
                reason = f"Could not save the restart record. {_error_reason(error)}"
                step = UNKNOWN_ERROR_STEP
            issue = report.issues.get(member)
            report.issues[member] = (FollowUp(report.targets[member], reason, step, operator=True) if issue is None else
                replace(issue, reason=f"{issue.reason.rstrip('.')}. {reason}", step=f"{issue.step} {step}", operator=True))

    def original_is_live(holder: staff.StaffRow) -> bool:
        assert report is not None
        worker = base_kind(holder.kind) == "worker"
        if worker and holder.id in saved_before:
            return False
        target = report.stop_targets.get(holder.id)
        if target is None:
            # With no signal target, the conversation check already proved this session live.
            return True
        try:
            if worker:
                live = herdr.read_conversation(str(holder.current_session))
                if not isinstance(live, herdr.LiveConversation) or target.pid not in live.pids:
                    return False
            return isinstance(sessions.process_liveness(target.pid, target.start), sessions.LiveSessionProcess)
        except errors:
            return False

    def remove_started(holder: staff.StaffRow, blocked_workers: set[staff.StaffId], *,
                       original_still_running: bool = False) -> None:
        if (base_kind(holder.kind) == "producer"
                and (isinstance(holder.exited, staff.Exited) or isinstance(holder.paused, staff.Paused))):
            _ = staff.resume(str(holder.id))
        resolved = resume_checks.worker_restores.resolved(holder.id)
        if report is not None and base_kind(holder.kind) in ("unit", "showrunner") and isinstance(holder.paused, staff.Paused):
            for member in members_by_holder[holder.id]:
                identity = staff.StaffId(member)
                if identity != holder.id and identity not in blocked_workers:
                    if report.reports_restart:
                        report.row_status[member] = "Work stays on hold"
                    else:
                        report.issues[member] = FollowUp(report.targets[member], "Work stays on hold",
                                                         "The director resumes the session when ready.")
        if original_still_running and holder.id not in resolved and original_is_live(holder):
            resolved.add(holder.id)
        done = [member for member in members_by_holder[holder.id]
                if (member_id := staff.StaffId(member)) not in blocked_workers
                and (member_id in resolved or not original_still_running and base_kind(record.rows_by_id[member_id].kind) != "worker")]
        if done:
            try:
                shutdown_record.remove_started(done)
            except (OSError, ValueError) as error:
                if report is None:
                    if isinstance(error, shutdown_record.RecordBusy):
                        for member in done:
                            row = record.rows_by_id[staff.StaffId(member)]
                            _report_record_busy(member, row.name, error, resume_retry([member]))
                        return
                    raise
                record_save_failures.update(dict.fromkeys(done, error))

    def start_holder(holder: staff.StaffRow, focus: bool,
                     success_report: RestartSuccessReport = RestartSuccessReport.START_ROW, *,
                     confirm_live: bool = False) -> RestartDisposition | None:
        began = time.monotonic()
        members = members_by_holder[holder.id]
        changed = role_changes_by_holder.get(holder.id, set())
        blocked_workers = refused_workers | changed
        for member in members:
            identity = staff.StaffId(member)
            if identity not in unconfirmed_workers or identity in blocked_workers:
                continue
            child = record.rows_by_id[identity]
            try:
                fresh = _after_unconfirmed_stop(child, pre_stop_codex)
            except errors as error:
                fresh = herdr.UnknownConversation(str(error))
            if not isinstance(fresh, herdr.StoppedConversation):
                blocked_workers.add(identity)
                _anomaly(child, "target process still runs; worker kept pending"
                         if isinstance(fresh, herdr.LiveConversation) else fresh.reason)
        blocked_by_holder[holder.id] = blocked_workers
        stop_sessions = {str(record.rows_by_id[staff.StaffId(member)].current_session) for member in members
                         if staff.StaffId(member) in stop_ids and staff.StaffId(member) not in blocked_workers}
        holder_observed = replace(observed, codex=herdr.CodexConversations(
            {identity: pids for identity, pids in observed.codex.live.items() if identity not in stop_sessions},
            observed.codex.unknown))
        resume_policies = {record.rows_by_id[identity].current_session: policy
                           for identity, policy in worker_policies.items() if identity not in blocked_workers}
        with (ExitStack() as locks, use_checked_resume_policies(resume_policies), staff.upkeep_lock_wait(lock_wait),
              startup_batch.use() if startup_batch is not None else nullcontext()):
            if report is not None:
                _ = locks.callback(report.step_time, holder.id, "start and restore", began)
            if operation is not None:
                _ = locks.callback(operation.release_rows, members)
            if stop_requested():
                return None
            _ = locks.enter_context(staff.row_operation(str(holder.id)))
            for member in members:
                if member != str(holder.id):
                    _ = locks.enter_context(staff.row_operation(member))
            if operation is not None:
                operation.release_rows(members)
            if stop_requested():
                return None
            shutdown_record.update(started=[], pending=[member for member in saved_by_holder[holder.id]
                                                       if staff.StaffId(member) not in changed])
            if holder.id in blocked_workers:
                return RestartDisposition.HELD
            current_record = staff.initial_snapshot()
            current = current_record.rows_by_id.get(holder.id)
            if current is None:
                gone = [member for member in members_by_holder[holder.id]
                        if staff.StaffId(member) not in current_record.rows_by_id]
                retired = current_record.by_id(holder.id) is not None
                name = str(holder.id) if retired else holder.name
                reason = "the producer is retired" if retired else "no staff row"
                try:
                    shutdown_record.forget(gone)
                except shutdown_record.RecordBusy as error:
                    _report_record_busy(holder.id, name, error, resume_retry(gone))
                    return RestartDisposition.REMOVED
                if report is not None:
                    report.row_status[holder.id] = "The restart entry was removed"
                    report.issues[holder.id] = FollowUp(name, reason if retired else "The staff row is gone", "")
                print(f"{name}: restart anomaly: {reason}; removed from the restart record", file=sys.stderr)
                return RestartDisposition.REMOVED
            current_record = replace(current_record, rows=tuple(row for row in current_record.rows if row.id not in blocked_workers))
            if base_kind(current.kind) in ("unit", "showrunner") and isinstance(current.exited, staff.Exited):
                if report is not None:
                    step = "The director resumes the session when ready." if report.reboot else "The session stays stopped."
                    for member in members_by_holder[holder.id]:
                        if report.reports_restart:
                            report.row_status[member] = f"{current.name} is exited"
                        else:
                            report.issues[member] = FollowUp(report.targets[member], f"{current.name} is exited", step)
                print(f"{current.name}: exited")
                return RestartDisposition.HELD
            director = base_kind(current.kind) in ("unit", "showrunner")
            paused = director and isinstance(current.paused, staff.Paused)
            scope = WorkerRestartScope.SELECTED_ROWS if paused else worker_scope

            def session_still_running() -> RestartDisposition:
                assert report is not None
                issue = report.issues.get(current.id)
                reason = f"{issue.reason.rstrip('.')}. " if issue is not None else ""
                report.failure(current.id, current.name,
                    reason + "The session did not stop, so this command did not restart it")
                try:
                    if scope is WorkerRestartScope.FOLLOW_OWNER and director:
                        _ = _restore_workers(current, current_record, observed=holder_observed,
                                             reports=resume_checks.worker_restores, owner_restarted=False)
                finally:
                    remove_started(current, blocked_workers, original_still_running=True)
                return RestartDisposition.DID_NOT_STOP

            def check_failed_stop() -> herdr.LiveConversation | herdr.StoppedConversation | RestartDisposition:
                if report is None or not report.reports_restart:
                    observed_stop = _after_unconfirmed_stop(current, pre_stop_codex)
                    if isinstance(observed_stop, herdr.UnknownConversation):
                        raise OSError(observed_stop.reason)
                    return observed_stop
                retrying = holder.id in unreadable_stops
                target = report.stop_targets.get(current.id)
                try:
                    state = sessions.process_liveness(target.pid, target.start) if target is not None else None
                    if isinstance(state, sessions.LiveSessionProcess):
                        evidence = state
                    elif isinstance(state, sessions.SessionLivenessUnknown):
                        evidence = herdr.UnknownConversation(state.reason)
                    elif retrying:
                        evidence = herdr.read_conversation(str(current.current_session))
                    else:
                        evidence = _after_unconfirmed_stop(current, pre_stop_codex)
                except errors as error:
                    evidence = herdr.UnknownConversation(_error_reason(error))
                if isinstance(evidence, sessions.LiveSessionProcess):
                    return session_still_running()
                if isinstance(evidence, herdr.LiveConversation) and evidence.pids:
                    if target is None:
                        return session_still_running()
                    if evidence.kind == "claude":
                        return evidence
                if isinstance(evidence, herdr.StoppedConversation):
                    return evidence
                issue = report.issues.get(current.id)
                reason = f"{issue.reason.rstrip('.')}. " if issue is not None else ""
                if not report.named_restart and not retrying:
                    detail = evidence.reason if isinstance(evidence, herdr.UnknownConversation) else "Could not confirm the restart"
                    if director and scope is WorkerRestartScope.FOLLOW_OWNER:
                        unreadable_stops[holder.id] = detail
                    raise OSError(detail)
                report.failure(current.id, current.name, reason + unreadable_stops.get(holder.id, "Could not confirm the restart"))
                return RestartDisposition.HELD

            if confirm_live:
                live = herdr.read_conversation(str(current.current_session))
                if not isinstance(live, herdr.LiveConversation):
                    _anomaly(current, live.reason if isinstance(live, herdr.UnknownConversation)
                             else "The session stopped before the retry")
                    return RestartDisposition.HELD
                remove_started(current, blocked_workers)
                return RestartDisposition.RESTORED
            if holder.id in unconfirmed:
                fresh = check_failed_stop()
                if isinstance(fresh, RestartDisposition):
                    return fresh
                if isinstance(fresh, herdr.LiveConversation):
                    if report is not None and base_kind(current.kind) != "worker":
                        report.finish(current.id)
                    try:
                        if base_kind(current.kind) == "worker" or scope is WorkerRestartScope.FOLLOW_OWNER:
                            _ = _restore_workers(current, current_record, observed=holder_observed,
                                                 reports=resume_checks.worker_restores)
                    except WorkerRestoreIncomplete:
                        remove_started(holder, blocked_workers)
                        raise
                    print(f"{current.name}: unchanged")
                    remove_started(current, blocked_workers)
                    return RestartDisposition.RESTORED
            facts = session_staff.RowResolver(current_record)
            opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt | PausedRestartNotice = NO_RESTART_MESSAGE
            if director and isinstance(current.paused, staff.Paused):
                opening = PausedRestartNotice(why, current.paused)
            elif director:
                opening = herdr.OpeningPrompt(resume_message.resume_message(why, workers=resume_message.worker_mode()))
            launch_row = (start_row if success_report is RestartSuccessReport.START_ROW else
                          partial(start_row, success_report=success_report))
            if base_kind(current.kind) == "worker":
                launch_row = partial(launch_row, live_worker_recovery=LiveWorkerRecovery.RESTORE_BEFORE_REMOVAL)
            try:
                if scope is WorkerRestartScope.FOLLOW_OWNER:
                    pane = launch_row(current, current_record, client, present=focus, resolver=facts, observed=holder_observed,
                                      opening=opening, resume_checks=resume_checks)
                else:
                    pane = launch_row(current, current_record, client, present=focus, resolver=facts,
                                      target_account="" if isinstance(account, AllRestartAccounts) else account,
                                      worker_scope=scope, observed=holder_observed, opening=opening, resume_checks=resume_checks)
            except WorkerRestoreIncomplete:
                remove_started(holder, blocked_workers)
                raise
            remove_started(current, blocked_workers)
            return RestartDisposition.STARTED if pane else RestartDisposition.RESTORED

    restarted: set[Path] = set()

    def record_start(holder: staff.StaffRow, disposition: RestartDisposition) -> None:
        members = members_by_holder[holder.id]
        if disposition in (RestartDisposition.HELD, RestartDisposition.REMOVED):
            return
        ready.update(member for member in members if staff.StaffId(member) not in blocked_by_holder[holder.id])
        if disposition is RestartDisposition.DID_NOT_STOP:
            return
        if report is not None and base_kind(holder.kind) != "worker":
            if (select_only and disposition is RestartDisposition.RESTORED
                    and report.discovery.get(holder.id) is not NamedSessionState.STOPPED):
                report.row_status[holder.id] = (
                    "The session already runs, so this command did not restart it. "
                    + f"Run agents restart --all --only {holder.id} to restart it")
            else:
                report.finish(holder.id)
        if disposition is RestartDisposition.STARTED and isinstance(holder.worktree, staff.PresentWorktree):
            restarted.add(holder.worktree.path)

    failed_starts: list[FailedHolderStart] = []
    start_failed = False
    focused: staff.StaffId | None = None

    def finish_start(identity: staff.StaffId, future: Future[RestartDisposition | None]) -> None:
        nonlocal exit_code, start_failed
        holder = holders[identity]
        try:
            disposition = future.result()
            if disposition is None:
                defer_resume(identity)
            else:
                record_start(holder, disposition)
        except ClaudeTrustWriteFailed:
            exit_code = 1
            if report is not None:
                report.failure(identity, holder.name, "Could not write the account trust record")
        except shutdown_record.RecordBusy as error:
            record_busy(holder, error, resuming=True)
        except (staff.StaffRefused, RestartReadinessUnconfirmed) as error:
            if select_only and isinstance(error, RestartReadinessUnconfirmed):
                failed_starts.append(FailedHolderStart(holder, identity == focused, error))
            else:
                _anomaly(holder, error)
        except errors as error:
            failed_starts.append(FailedHolderStart(holder, identity == focused, error))
        except BaseException as error:
            if report is None or not _DETACHED_CHILD.get():
                raise
            report.detached_row_failure(identity, error)
            start_failed = True

    def retry_start(failed: FailedHolderStart, *, confirm_only: bool = False) -> None:
        nonlocal exit_code
        holder = failed.holder
        fresh: herdr.LiveConversation | herdr.StoppedConversation | herdr.UnknownConversation
        fresh = herdr.UnknownConversation(str(failed.error))
        retry_stop = holder.id in unreadable_stops and not stop_requested()
        if not retry_stop and not stop_requested() and base_kind(holder.kind) in ("unit", "showrunner"):
            try:
                fresh = herdr.read_conversation(str(holder.current_session))
            except errors:
                pass
        became_live = (select_only and report is not None and isinstance(fresh, herdr.LiveConversation)
                       and report.discovery.get(holder.id) is NamedSessionState.STOPPED)
        if not retry_stop and not became_live and (
                confirm_only or isinstance(failed.error, RestartReadinessUnconfirmed)
                or not isinstance(fresh, herdr.StoppedConversation)):
            if not isinstance(failed.error, WorkerRestoreIncomplete):
                _anomaly(holder, failed.error)
            return
        try:
            disposition = start_holder(holder, failed.focus, RestartSuccessReport.CALLER, confirm_live=became_live)
            if disposition is None:
                if not isinstance(failed.error, WorkerRestoreIncomplete):
                    _anomaly(holder, failed.error)
                return
            record_start(holder, disposition)
            if (select_only and report is not None and disposition is RestartDisposition.RESTORED
                    and holder.id in report.completed
                    and (holder.id in resume_checks.launched or isinstance(failed.error, RestartReadinessUnconfirmed))):
                report.start_errors[holder.id] = _error_reason(failed.error)
            if disposition is RestartDisposition.STARTED:
                print(f"{holder.name}: down; started")
        except ClaudeTrustWriteFailed:
            exit_code = 1
            if report is not None:
                report.failure(holder.id, holder.name, "Could not write the account trust record")
        except shutdown_record.RecordBusy as error:
            record_busy(holder, error, resuming=True)
        except staff.StaffRefused as error:
            _anomaly(holder, error)
        except errors as error:
            if (select_only and not confirm_only and not became_live and report is not None
                    and report.discovery.get(holder.id) is NamedSessionState.STOPPED):
                retry_start(FailedHolderStart(holder, failed.focus, error), confirm_only=True)
            elif isinstance(error, WorkerRestoreIncomplete):
                return
            elif report is not None:
                report.failure(holder.id, holder.name, _error_reason(error))
            else:
                print(f"{holder.name}: down: {_error_reason(error)}")

    dependent_workers: dict[staff.StaffId, staff.StaffId] = {}
    for identity, holder in holders.items():
        if base_kind(holder.kind) == "worker":
            parent = record.parent_of(holder)
            if parent is not None and parent.id in holders:
                dependent_workers[identity] = parent.id

    server_checked = False

    def prepare_server(first: staff.StaffId | None) -> None:
        nonlocal focused, server_checked
        if server_checked:
            return
        server_checked = True
        try:
            server = herdr.restore_server(client.session, int(pane_reader.PROGRAM_TIMEOUT_SECONDS * 1000),
                                          session_kind=herdr.security_session())
            if isinstance(server, herdr.WindowServerCreated):
                focused = first
        except errors as error:
            _discovery_anomaly(f"Could not restore the server: {_error_reason(error)}")
        if stop_all:
            pane_evidence.close()
            _ = pane_evidence.enter_context(herdr.pane_evidence_run())

    completed: SimpleQueue[tuple[str, staff.StaffId]] = SimpleQueue()
    stop_futures: dict[staff.StaffId, Future[tuple[bool, tuple[staff.StaffId, ...]] | None]] = {}
    start_futures: dict[staff.StaffId, Future[RestartDisposition | None]] = {}
    stopped_holders = set(holders).difference(stopping if stop_all else ())
    pending_starts = set(holders) if after_stop is AfterStop.RESTART else set[staff.StaffId]()
    with ThreadPoolExecutor(max_workers=max(1, min(16, len(stopping)))) as stop_pool, \
            ThreadPoolExecutor(max_workers=max(1, len(holders))) as start_pool:
        if stop_all and stopping:
            recorded = [Event() for _ in range(len(stopping) + 1)]
            recorded[0].set()
            for index, (identity, holder) in enumerate(stopping.items()):
                future = stop_pool.submit(copy_context().run, stop_holder, holder, recorded[index], recorded[index + 1])
                stop_futures[identity] = future
                future.add_done_callback(lambda _, identity=identity: completed.put(("stop", identity)))

        while True:
            for identity, holder in holders.items():
                if identity not in pending_starts or identity not in stopped_holders:
                    continue
                if stop_failed:
                    continue
                if stop_requested():
                    defer_resume(identity)
                    pending_starts.remove(identity)
                    continue
                if (parent := dependent_workers.get(identity)) is not None and parent not in ready:
                    continue
                prepare_server(identity)
                pending_starts.remove(identity)
                future_start = start_pool.submit(copy_context().run, start_holder, holder, identity == focused)
                start_futures[identity] = future_start
                future_start.add_done_callback(lambda _, identity=identity: completed.put(("start", identity)))
            if not stop_futures and not start_futures:
                if stop_failed or start_failed or not failed_starts:
                    break
                by_owner = {failed.holder.id: failed for failed in failed_starts}
                failed_starts.clear()
                for identity in holders:
                    if (failed := by_owner.get(identity)) is not None:
                        retry_start(failed)
                continue
            stage, identity = completed.get()
            if stage == "stop":
                record_stop(identity, stop_futures.pop(identity))
                stopped_holders.add(identity)
            else:
                finish_start(identity, start_futures.pop(identity))

    if stop_failed:
        raise DetachedRowsFailed("One or more session stops failed")
    if start_failed:
        resume_checks.worker_restores.report()
        for failed in failed_starts:
            if not isinstance(failed.error, WorkerRestoreIncomplete):
                _anomaly(failed.holder, failed.error)
        report_record_save_failures(report)
        raise DetachedRowsFailed("One or more session resumes failed")
    if after_stop is AfterStop.KEEP_STOPPED:
        return 0
    if report is not None and report.reboot and not stop_all and not holders and not stop_requested():
        prepare_server(None)
    for identity in pending_starts.intersection(holders):
        if stop_requested():
            defer_resume(identity)
        elif (parent := dependent_workers.get(identity)) is not None:
            _anomaly(holders[identity], f"The director {record.rows_by_id[parent].name} is not ready")
    if ready:
        try:
            _ = client.sort_tabs()
        except errors as error:
            print(f"restart: layout anomaly: {str(error).splitlines()[0]}", file=sys.stderr)
    if restarted:
        from scripts.worktree import worktree_records, worktrees

        try:
            scope = worktrees.RestartedWorktrees(frozenset(
                worktrees.moved_launch_folder(path).resolve() for path in restarted))
            for link in worktrees.old_worktree_links(remove_unused=True, scope=scope):
                if link.removed:
                    print(f"restart: removed old worktree link {link.old}")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, worktree_records.Refused) as error:
            print(f"restart: kept old worktree links: {_error_reason(error)}", file=sys.stderr)
    def save_first_report() -> None:
        if (not _DETACHED_CHILD.get() or report is None or not report.reports_restart
                or (log := report.log_stream) is None):
            return
        first = replace(report, issues=report.issues.copy())
        report_record_save_failures(first)
        lines = [*first.lines(), "The continuation checks are in progress."]
        _save_detached_report(log, "\n".join(lines) + "\n" + report.timing_lines())

    resume_checks.report(before_progress=save_first_report)
    report_record_save_failures(report)
    return exit_code


def _save_detached_report(log: io.FileIO, result: str) -> None:
    _write_log(log, result)
    os.fsync(log.fileno())


def _run_detached_child(action: Callable[[], int], report: BulkReport, log_fd: int, *, dry_run: bool) -> int:
    claimed = False
    result_offset = None
    output = io.StringIO()
    stage = "Could not claim the log"
    step = _plain_terminal_step(report.retry)
    handlers = ExitStack()
    report_committed = False

    def request_stop(number: int, _frame: object) -> None:
        if not report_committed and report.stop_signal is None:
            report.stop_signal = signal.Signals(number)

    def report_text(failure: FollowUp | None, prefix: str) -> str:
        return prefix + "\n".join(report.lines(dry_run=dry_run, failure=failure)) + "\n"

    def save_report(log: io.FileIO, failure: FollowUp | None, *, prefix: str = "") -> None:
        nonlocal report_committed
        received = report.stop_signal
        offset = log.tell()
        if report.reports_restart and not dry_run:
            report.record_failure_notices(report.follow_ups(failure=failure))
        _save_detached_report(log, report_text(failure, prefix) + report.timing_lines())
        report_committed = True
        # Include a signal that arrived during the first sync.
        if report.stop_signal != received:
            _ = log.truncate(offset)
            _ = log.seek(offset)
            _save_detached_report(log, report_text(failure, prefix) + report.timing_lines())

    # Update test_detached_child_reports_each_fault_after_the_claim when you change these steps.
    try:
        for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
            _ = handlers.callback(signal.signal, number, signal.getsignal(number))
            _ = signal.signal(number, request_stop)
        claimed = _claim_log(report.log)
        if not claimed:
            return 0

        stage = f"Could not write the log at {report.log}. The command did not start"
        with io.FileIO(log_fd, "wb", closefd=False) as log:
            _ = log.seek(0, os.SEEK_END)
            report.log_stream = log
            stage = "Could not complete the detached command"
            token = _BULK_REPORT.set(report)
            child_token = _DETACHED_CHILD.set(True)
            try:
                with redirect_stdout(output), redirect_stderr(output):
                    code = action()
            finally:
                _DETACHED_CHILD.reset(child_token)
                _BULK_REPORT.reset(token)
            failure = None
            if code:
                detail = _error_reason(output.getvalue().strip() or stage).removeprefix("shutdown: ")
                failure = report.issues.get("") or FollowUp(report.command, detail,
                    UNKNOWN_ERROR_STEP, operator=True)
            stage = "Could not write the report"
            result_offset = log.tell()
            save_report(log, failure)
        return code if dry_run else report.exit_status(code)
    except BaseException as error:
        detail = _error_reason(error)
        if isinstance(error, SystemExit):
            lines = output.getvalue().strip().splitlines()
            detail = lines[-1] if lines else detail
        if not claimed and _log_claim_pid(report.log) != os.getpid():
            print(f"{stage} at {report.log}. {detail}", file=sys.stderr, flush=True)
            return 2
        prefix = ""
        if isinstance(error, StopPlanWriteFailed):
            stage = f"Could not write the log at {report.log}. The command did not start"
            prefix = "\n"
        if report.stop_plan_recorded or result_offset is not None:
            step = UNKNOWN_ERROR_STEP
        failure = FollowUp(report.command, f"{stage}. {detail}", step, operator=True)
        try:
            with io.FileIO(log_fd, "wb", closefd=False) as log:
                if result_offset is not None:
                    _ = log.truncate(result_offset)
                _ = log.seek(0, os.SEEK_END)
                save_report(log, failure, prefix=prefix)
        except BaseException as log_error:
            report_committed = True
            print(f"Could not finish writing the log at {report.log}. {_error_reason(log_error)}",
                  file=sys.stderr, flush=True)
            print(report_text(failure, prefix), end="", file=sys.stderr, flush=True)
        return 2
    finally:
        handlers.close()


class DetachedCommandOptions(argparse.Namespace):
    account: str | None = None
    all: bool = False
    only: str = ""
    why: str = DEFAULT_RESTART_CAUSE
    dry_run: bool = False
    here: bool = False


def main() -> int:
    """Run detached restart work and save its output."""
    if __name__ == "__main__":
        sys.modules["scripts.agents.restart"] = sys.modules[__name__]
    parser = argparse.ArgumentParser(add_help=False)
    _ = parser.add_argument("--log", type=Path, required=True)
    _ = parser.add_argument("--log-fd", type=int, required=True)
    _ = parser.add_argument("--ready-fd", type=int)
    _ = parser.add_argument("--notify-systemd", action="store_true")
    _ = parser.add_argument("--requester", default="")
    _ = parser.add_argument("--parent-report", type=json.loads)
    options, arguments = parser.parse_known_args()
    log = cast(Path, options.log)
    data = cast(DetachedReport | None, options.parent_report)
    stop = arguments[:1] == ["stop"]
    title = "agents stop --all" if stop else "agents restart"
    if data is not None:
        report = BulkReport(log, title, data["retry"])
        report.receive(data)
    else:
        selection = argparse.ArgumentParser(add_help=False)
        _ = selection.add_argument("--all", action="store_true")
        _ = selection.add_argument("--only", required=True)
        _ = selection.add_argument("--dry-run", action="store_true")
        if stop:
            _ = selection.add_argument("--account")
        else:
            _ = selection.add_argument("account", nargs="?")
            _ = selection.add_argument("--why", default=DEFAULT_RESTART_CAUSE)
            _ = selection.add_argument("--here", action="store_true")
        scope, _ = selection.parse_known_args(arguments[1:], namespace=DetachedCommandOptions())
        command = BulkCommand("stop" if stop else "restart", account=scope.account, all_rows=scope.all,
            only=tuple(identity for identity in scope.only.split(",") if identity),
            why=scope.why, dry_run=scope.dry_run, here=scope.here)
        report = BulkReport(log, title, command.retry())
        report.targets.update((identity, identity) for identity in command.only)
        report.fixed_targets = frozenset(report.targets)

    def action() -> int:
        try:
            stop_resume.notify_ready(cast(int | None, options.ready_fd), systemd=cast(bool, options.notify_systemd))
        except (OSError, ValueError) as error:
            detail = error.strerror if isinstance(error, OSError) else None
            raise DetachedReadinessFailed(
                f"Could not confirm the detached process is ready. {detail or _error_reason(error)}") from error
        command = cast(AgentsCommand, cast(object, import_module("scripts.agents.shutdown")))
        _ = os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
        _ = os.environ.pop("CODEX_THREAD_ID", None)
        return command.main(arguments)

    code = _run_detached_child(action, report, cast(int, options.log_fd), dry_run="--dry-run" in arguments)
    if (received := report.stop_signal) is not None:
        if __name__ == "__main__":
            _ = signal.signal(received, signal.SIG_DFL)
            signal.raise_signal(received)
        return 128 + received
    return code


if __name__ == "__main__":
    raise SystemExit(main())
