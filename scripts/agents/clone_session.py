"""Fork a live conversation into a separate staff row."""
from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic
from typing import Literal
from urllib.parse import quote

from scripts.accounts import accounts
from scripts.agents import code_mode, member_account, member_launch, pane_record, producer_creation, producer_lifecycle, remote, stop_resume
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch
from scripts.lib import build_folders, claude_flags, models_registry, session_footer
from scripts.message import sessions
from scripts.production import staff
from scripts.production.development_roles import base_kind
from scripts.whoami.account import NAMED_ACCOUNT_VARIABLES, named_account_environment


AgentKind = Literal["claude", "codex"]
_ACCOUNT_VARIABLE = {"claude": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME"}
_ACCOUNT_KEYS = {
    "claude": frozenset(("HOME", *NAMED_ACCOUNT_VARIABLES, "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY",
                         "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")),
    "codex": frozenset(("HOME", "CODEX_HOME", "CODEX_API_KEY", "OPENAI_API_KEY", "OPENAI_BASE_URL")),
}


def _account_environment(kind: AgentKind, process: pane_reader.NativeAgentProcess) -> dict[str, str]:
    return {key: process.environment[key] for key in _ACCOUNT_KEYS[kind] if key in process.environment}


def _account_home(kind: AgentKind, process: pane_reader.NativeAgentProcess) -> Path:
    configured = process.environment.get(_ACCOUNT_VARIABLE[kind])
    path = Path(configured) if configured else Path(process.environment.get("HOME", "")) / f".{kind}"
    if not path.is_absolute():
        raise ValueError(f"{process.current_identity}: the {kind} account home is unknown")
    return path


@dataclass(frozen=True)
class CloneSource:
    name: str
    pane: str
    kind: AgentKind
    launch: herdr.ForegroundLaunch
    producer_clone: staff.ProducerClone | staff.NotAClone
    owner_kind: staff.Kind | None = None

    @property
    def identity(self) -> str:
        return self.launch.process.current_identity


@dataclass(frozen=True)
class ProducerForkProfile:
    owner: staff.StaffRow
    configuration: models_registry.LaunchModelConfiguration
    settings: models_registry.LaunchSettings


def _fork_account(source: CloneSource, home: Path, owner: staff.StaffRow | None) -> tuple[Path, dict[str, str]]:
    environment = _account_environment(source.kind, source.launch.process)
    if owner is None or owner.kind != "test_producer":
        return home, environment
    selected = member_account.resume_account(source.kind, owner)
    target = selected.home if isinstance(selected, accounts.CodexWorkersAccount) else selected.dir
    if target.resolve() == home.resolve():
        return home, environment
    retained = {"HOME": environment["HOME"]} if "HOME" in environment else {}
    account = ({"CODEX_HOME": str(target)} if source.kind == "codex" else named_account_environment(target))
    return target, {**retained, **account}


def _source_id(reference: str, record: staff.StaffSnapshot) -> str:
    member = record.by_member_reference(reference)
    if member is None and "/" in reference:
        member = record.by_path(reference)
    if member is not None:
        return member.current_session
    named = [row for row in record.rows if row.name == reference]
    if len(named) > 1:
        raise ValueError(f"{reference}: several staff rows match; use the staff ID")
    if named:
        return named[0].current_session
    try:
        return staff.native_id(reference)
    except staff.StaffRefused:
        pass
    identities = {match.session for path in pane_record.record_directory().glob("*.json")
                  for match in pane_launch.named_references(reference, record, pane_record.read_strict(path.stem))
                  if isinstance(match, pane_launch.NativeLaunchReference)}
    if len(identities) > 1:
        raise ValueError(f"{reference}: several saved sessions match. Use the native session ID.")
    if not identities:
        raise ValueError(f"{reference}: no saved session name matches. Use the native session ID.")
    return identities.pop()


def _source(reference: str, record: staff.StaffSnapshot) -> tuple[CloneSource, herdr.Herdr]:
    identity = _source_id(reference, record)
    claude = sessions.session_processes(identity)
    if isinstance(claude, sessions.SessionLivenessUnknown):
        raise ValueError(f"{reference}: {claude.reason}")
    if claude.pids:
        live = herdr.LiveConversation("claude", claude.pids)
    else:
        live = herdr.read_conversation(identity, "codex")
        if not isinstance(live, herdr.LiveConversation):
            reason = live.reason if isinstance(live, herdr.UnknownConversation) else "session is not live"
            raise ValueError(f"{reference}: {reason}")
    places: set[herdr.HerdrPlace] = set()
    for pid in live.pids:
        place = pane_reader.herdr_place_of(pid)
        if isinstance(place, pane_reader.UnprovedHerdrPlacement):
            raise ValueError(f"{reference}: {place.reason}")
        if isinstance(place, herdr.HerdrPlace):
            places.add(place)
    if len(places) != 1:
        raise ValueError(f"{reference}: expected one proved live Herdr pane, found {len(places)}")
    place = places.pop()
    client = herdr.Herdr(place.session)
    tabs = client.tab_sessions()
    if any(tab.session_id == identity and tab.pane_id != place.pane for tab in tabs):
        raise ValueError(f"{reference}: several tabs match")
    launch = client.foreground_launch(place.pane, live.kind)
    if launch.process.current_identity != identity or launch.pid not in live.pids:
        raise ValueError(f"{reference}: the source pane changed sessions")
    member = record.by_current_session(identity)
    label = next((tab.label for tab in tabs if tab.pane_id == place.pane and tab.label), reference)
    producer_clone = staff.ProducerClone(member.id) if member is not None and base_kind(member.kind) == "producer" else staff.NotAClone()
    return CloneSource(member.name if member is not None else label, place.pane, live.kind, launch, producer_clone,
                       member.kind if member is not None else None), client


def _live_settings(source: CloneSource, client: herdr.Herdr, home: Path) -> models_registry.LaunchSettings:
    terminal = client.command_terminal(source.pane)
    footer = client.command_footer(source.pane, terminal, target=source.identity, codex=source.kind == "codex",
                                   owner_kind=source.owner_kind)
    if source.kind == "claude":
        current = session_footer.current_claude_model(footer)
        model = f"claude-{current.model}" if current.model else ""
        effort = current.effort
    else:
        pairs = accounts.codex_pane_models(
            client, source.pane, terminal, source.identity, home, footer, retry_rollout=True, owner_kind=source.owner_kind)
        if len(pairs) > 1:
            raise ValueError(f"{source.name}: the live pane reports conflicting model and effort")
        shown = next(iter(pairs), session_footer.ScreenModel())
        model, effort = shown.model, shown.effort
    if not model or not effort:
        missing = "model and effort" if not (model or effort) else "effort" if model else "model"
        raise ValueError(f"{source.name}: cannot prove the current {missing} from the live pane")
    return models_registry.LaunchSettings(source.kind, model, effort, "")


def _arguments(source: CloneSource, settings: models_registry.LaunchSettings, name: str) -> list[str]:
    if isinstance(source.producer_clone, staff.ProducerClone):
        prompt = (f"You are {name}, a clone of {source.name}. "
                  f"Do not continue the ongoing work of {source.name}. "
                  "Do new actions that Nate gives you.")
    else:
        prompt = (f"You are {name}, a clone of {source.name}. Use {name} as your session name. "
                  f"Messages to {source.name} are for the source session. "
                  "Wait for a request addressed to you.")
    if source.kind == "codex":
        return member_launch.codex_command(("--", prompt), operation="fork", identity=source.identity,
            settings=settings).arguments
    launched = claude_flags.parse_claude_arguments(source.launch.arguments)
    arguments = pane_record.claude_conversation_arguments(source.identity, name,
        pane_record.ClaudeResumeSettings(settings.model, settings.effort),
        launched.plugin_directories, remote_control=True, fork=True,
        mode=code_mode.live_mode(None, source.launch.process.environment))
    return [*arguments, "--", prompt]


def _clone_record(name: str) -> Path:
    return pane_record.record_directory() / f".clone-{quote(name.casefold(), safe='')}"


def _publish_clone(name: str, native: str, folder: Path, home: Path,
                   provenance: staff.ProducerClone | staff.NotAClone) -> staff.StaffRow:
    machine = remote.local_machine()
    if isinstance(provenance, staff.ProducerClone):
        return producer_creation.admit_clone(name, native, provenance, staff.PresentWorktree(machine, folder),
                                             staff.SessionHome(home))
    return staff.create_session(name, native, staff.SessionLaunchFolder(machine, folder), staff.SessionHome(home))


def _finish_clone(name: str, client: herdr.Herdr, pane: str, row: staff.StaffRow) -> None:
    _clone_record(name).unlink()
    try:
        client.remember_row_tab(row.id, pane)
    except (herdr_types.HerdrFailure, OSError, ValueError) as error:
        print(f"{name}: clone admitted. Cannot save the tab position ({error}).", file=sys.stderr)


def _recover_clone(reference: str, name: str, saved: dict[str, object]) -> int:
    match saved:
        case {"name": str() as label, "source": str() as source, "native": str() as native,
              "server": str() as server, "pane": str() as pane, "folder": str() as directory,
              "home": str() as account, "producer": str() as producer} if label == name:
            pass
        case _:
            raise ValueError(f"{name}: the saved clone record does not match this request")
    native = staff.native_id(native)
    folder, home = Path(directory), Path(account)
    path = _clone_record(name)
    with build_folders.hold_checkout_publication(folder), producer_creation.operation(name):
        if producer_creation.read_record(path) != saved or _source_id(reference, staff.initial_snapshot()) != source:
            raise ValueError(f"{name}: the saved fork changed or has a different source")
        entry = pane_record.read_strict(server).get(pane)
        if entry is None:
            raise ValueError(f"{name}: the saved launch does not identify the fork")
        if "staff_id" in entry:
            authority = staff.authority_snapshot()
            if authority.completeness is staff.StaffCompleteness.INCOMPLETE:
                raise staff.StaffUnreadable("the staff authority snapshot is incomplete")
            owner = authority.by_id(staff.StaffId(entry["staff_id"]))
            if owner is None or owner.id != native or owner.current_session != native:
                raise ValueError(f"{name}: the staff reference does not identify the saved fork")
            kind = pane_launch.current_kind(owner)
        else:
            if entry["session_id"] != native:
                raise ValueError(f"{name}: the saved launch does not identify the fork")
            kind = pane_launch.saved_kind(entry)
        client = herdr.Herdr(server)
        launch = client.foreground_launch(pane, kind)
        if (launch.process.current_identity != native or Path(launch.cwd).resolve() != folder
                or _account_home(kind, launch.process) != home):
            raise ValueError(f"{name}: the fork no longer matches its saved launch")
        provenance = staff.ProducerClone(staff.StaffId(producer)) if producer else staff.NotAClone()
        machine = remote.local_machine()
        location = (staff.PresentWorktree(machine, folder) if isinstance(provenance, staff.ProducerClone)
                    else staff.SessionLaunchFolder(machine, folder))
        row = staff.recover_clone_publication(name, native, location, staff.SessionHome(home), provenance)
        if row is None:
            if "staff_id" in entry:
                raise ValueError(f"{name}: the staff authority cannot confirm the saved fork")
            row = _publish_clone(name, native, folder, home, provenance)
        _finish_clone(name, client, pane, row)
    print(f"{name}: recovered clone {native} in pane {pane}")
    return 0


def _admit_clone(name: str, source: CloneSource, client: herdr.Herdr, launched: herdr.ForkLaunched,
                 prepared: herdr.PreparedAgentEnvironment, environment: dict[str, str], home: Path,
                 profile: ProducerForkProfile | staff.NotAClone) -> str:
    pane, terminal = launched.pane, launched.terminal
    try:
        native = stop_resume.wait_for_native_session(client, pane,
            monotonic() + pane_reader.PROGRAM_TIMEOUT_SECONDS, kind=source.kind)
        clone = client.foreground_launch(pane, source.kind)
        if native == source.identity or native != clone.process.current_identity:
            raise ValueError(f"{name}: pane {pane} did not start a separate session")
        if _account_environment(source.kind, clone.process) != environment:
            raise ValueError(f"{name}: pane {pane} did not use the source account environment")
        if Path(clone.cwd).resolve() != prepared.directory:
            raise ValueError(f"{name}: pane {pane} did not start in the source folder")
        if client.command_terminal(pane) != terminal:
            raise ValueError(f"{name}: pane {pane} changed terminals")
        record = staff.initial_snapshot()
        if isinstance(profile, ProducerForkProfile):
            current_owner = record.by_id(profile.owner.id)
            if (current_owner is None or current_owner.current_session != source.identity
                    or current_owner.ownership != profile.owner.ownership
                    or client.foreground_launch(source.pane, source.kind) != source.launch):
                raise ValueError(f"{source.name}: the source owner changed during the fork")
            pane_record.verify_native_profile(profile.settings, clone.arguments, clone.process.environment, home)
        if any(row.name.casefold() == name.casefold() for row in record.all_rows):
            raise ValueError(f"{name}: another staff row has this name")
        if any(native in (row.id, row.current_session) for row in record.all_rows):
            raise ValueError(f"{name}: the fork identity already belongs to another session")
        entry = pane_record.launch(pane, native, clone.cwd, clone.process.environment, clone.arguments, kind=source.kind)
        entry.update(name=name, pid=clone.pid, proc_start=clone.process.started, config_dir=str(home))
        pane_launch.retain_implicit_claude_home(entry, clone.process.environment)
        path = _clone_record(name)
        try:
            pane_record.write(client.session, entry)
            provenance = source.producer_clone
            producer_creation.write_record(path, {
                "name": name, "source": source.identity, "native": native, "server": client.session,
                "pane": pane, "folder": str(prepared.directory), "home": str(home),
                "producer": provenance.source if isinstance(provenance, staff.ProducerClone) else "",
            })
            try:
                row = _publish_clone(name, native, prepared.directory, home, provenance)
            except staff.StaffUnreadable as error:
                raise _AdmissionUnconfirmed(
                    f"{name}: staff admission is unconfirmed. Pane {pane} and its launch are retained."
                ) from error
        except (OSError, ValueError, staff.StaffRefused):
            path.unlink(missing_ok=True)
            pane_launch.retire_launch(pane_record.record_path(client.session), pane, entry)
            raise
    except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError, staff.StaffRefused) as error:
        if not client.close_terminal_pane(pane, terminal):
            raise ValueError(f"{name}: fork pane {pane} closure is unconfirmed ({error})") from error
        raise ValueError(f"{name}: fork pane {pane} closed after refusal ({error})") from error
    if isinstance(profile, ProducerForkProfile):
        receipt = pane_launch.ProducerForkReceipt(profile.owner.id, staff.StaffId(source.identity),
            row.id, row.current_session, clone.pid, clone.process.started, pane)
        request = pane_record.producer_launch_request(
            row, row.current_session, prepared.directory, home, profile.settings, profile.configuration, fork=receipt)
        with (pane_launch.producer_launch_request(request), pane_launch.producer_publication_configuration(profile.configuration)):
            row = pane_launch.staff_admitted(row)
        binding = pane_record.read(client.session).get(pane)
        if binding is None or not binding.get("producer_binding", False):
            raise _AdmissionUnconfirmed(f"{name}: the fork pane publication is unconfirmed. The staff and pane are retained.")
    _finish_clone(name, client, pane, row)
    return native


class _AdmissionUnconfirmed(RuntimeError):
    """Staff may have committed the row before its reply failed."""


def run(reference: str, name: str) -> int:
    staff.validate_name("session", name)
    producer_creation.check_name(name)
    if saved := producer_creation.read_record(_clone_record(name)):
        return _recover_clone(reference, name, saved)
    record = staff.initial_snapshot()
    producer_lifecycle.require_free_name(name, record)
    source, client = _source(reference, record)
    checkout = Path(source.launch.cwd).resolve()
    with build_folders.hold_checkout_publication(checkout), producer_creation.operation(name):
        if _clone_record(name).exists():
            raise ValueError(f"{name}: a fork is saved. Run the clone command again.")
        record = staff.initial_snapshot()
        producer_lifecycle.require_free_name(name, record)
        if producer_creation.record_path(name).exists():
            raise ValueError(f"{name}: producer creation is pending")
        source_home = _account_home(source.kind, source.launch.process)
        owner = None
        configuration = None
        profile: ProducerForkProfile | staff.NotAClone = staff.NotAClone()
        if isinstance(source.producer_clone, staff.ProducerClone):
            configuration = models_registry.launch_configuration(os.environ)
            owner = record.by_id(source.producer_clone.source)
            source_kind = owner.kind if owner is not None else None
            bound = source_kind == "test_producer" and (
                models_registry.producer_profile_is_bound(source.name, configuration)
                or models_registry.producer_profile_is_bound(name, configuration))
            settings = models_registry.producer_launch_settings(
                name=source.name if bound else "", kind=source_kind if bound else None, configuration=configuration)
            if bound and (owner is None or owner.current_session != source.identity):
                raise ValueError(f"{source.name}: the producer owner changed before the fork")
            if settings.kind != source.kind:
                if not bound:
                    raise ValueError(f"{source.name}: the producer family differs from the live conversation")
                settings = _live_settings(source, client, source_home)
            if bound and owner is not None:
                profile = ProducerForkProfile(owner, configuration, settings)
        else:
            settings = _live_settings(source, client, source_home)
        home, environment = _fork_account(source, source_home, owner)
        unset = _ACCOUNT_KEYS[source.kind].difference(environment)
        prepared = herdr.prepare_agent_environment(source.launch.cwd, environment, unset)
        if isinstance(prepared, herdr.nix_env.Refused):
            raise ValueError(prepared.reason)
        if prepared.directory != checkout:
            raise ValueError(f"{reference}: source folder changed before the fork")
        prepared = replace(prepared, env={**{key: value for key, value in prepared.env.items() if key not in unset},
                                          **environment},
                           unset_environment=(prepared.unset_environment | unset).difference(environment))
        if configuration is not None:
            prepared = replace(prepared, env=configuration.environment(prepared.env))
        if source.kind == "claude":
            # A clone continues the conversation of its source, so it keeps the mode of its source.
            mode = code_mode.live_mode(None, source.launch.process.environment)
            removed = frozenset({code_mode.CODE_MODE_ENV}) if isinstance(mode, staff.NoCodeMode) else frozenset[str]()
            prepared = replace(prepared, env=code_mode.launch_environment(mode, prepared.env),
                               unset_environment=prepared.unset_environment | removed)
            code_mode.ensure_launch(prepared.env)
        if client.foreground_launch(source.pane, source.kind) != source.launch:
            raise ValueError(f"{reference}: source changed before the fork")
        arguments = _arguments(source, settings, name)
        launched = herdr.launch_prepared_agent(client.session, herdr.ForkTab(source.pane, name), prepared,
            source.kind, arguments, herdr.NoOpeningPrompt(), 90_000, agent=name, client=client)
        if isinstance(launched.outcome, herdr.PromptNotSubmitted):
            raise ValueError(f"{name}: {launched.outcome.reason}")
        if not isinstance(launched, herdr.ForkLaunched):
            raise ValueError(f"{name}: cannot prove the fork terminal")
        try:
            native = _admit_clone(name, source, client, launched, prepared, environment, home, profile)
        except _AdmissionUnconfirmed as error:
            raise ValueError(str(error)) from error
    print(f"{name}: cloned {source.name} as {native} in pane {launched.pane}")
    return 0
