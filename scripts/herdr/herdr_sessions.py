#!/usr/bin/env python3
"""List, attach, start or resume standalone Claude sessions in the shared herdr session.

Each standalone session uses a workspace with its tab name.
This module starts no separate herdr session.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import itertools
import os
import shlex
import subprocess
import sys
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from scripts.herdr import herdr, pane_launch
from scripts.message import sessions as native_sessions
from scripts.herdr import herdr_types

from scripts.message.sessions import UnreadableSessionRecord, live_session, read_session, sessions_dir  # noqa: E402

from scripts.production.showrunners import registered_showrunners, require_complete  # noqa: E402

from scripts.accounts import accounts  # noqa: E402
from scripts.whoami import account  # noqa: E402
from scripts.production import staff  # noqa: E402
from scripts.agents import code_mode, member_launch, remote
from scripts.lib import claude_flags, models_registry
from scripts.lib import names as display_names  # noqa: E402

USAGE = "usage: herdr_sessions.py list [--on <host>] | sort-tabs | attach <name> | focus <name> | attach-remote <host> <name> | start [--name N] [--cwd D] [-- <claude args>] | resume <name> --session-id ID --cwd D [--config-dir D] [--restore] [--prompt-file P] [--attach] [-- <claude args>]"
REMOTE_LIST_TIMEOUT = 15
SERVER_RESTORE_TIMEOUT_MS = 90_000
REMOTE_FOCUS_TIMEOUT = SERVER_RESTORE_TIMEOUT_MS // 1000 + REMOTE_LIST_TIMEOUT


@dataclass(frozen=True)
class RemoteHost:
    target: str

    def __post_init__(self) -> None:
        if not self.target or self.target.startswith("-") or any(character.isspace() for character in self.target):
            raise ValueError("remote host must be an SSH target, such as mac or user@mac")


def _remote_list(host: RemoteHost) -> int:
    try:
        result = subprocess.run(
            ["ssh", host.target, "~/.claude/scripts/lib/py", "~/.claude/scripts/herdr/herdr_sessions.py", "list"],
            capture_output=True, text=True, check=False, timeout=REMOTE_LIST_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        print(f"herdr_sessions: {host.target}: remote list timed out after {REMOTE_LIST_TIMEOUT} seconds", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"herdr_sessions: {host.target}: remote list failed: {' '.join(str(error).split())}", file=sys.stderr)
        return 1
    if result.returncode:
        reason = " ".join(result.stderr.split()) or "no error message"
        print(f"herdr_sessions: {host.target}: remote list failed (ssh exit {result.returncode}): {reason}", file=sys.stderr)
        return 1
    print(result.stdout, end="")
    return 0


def _attach_remote(host: RemoteHost, name: str) -> int:
    """Restore the server if needed, focus the tab, and attach with the local client."""
    try:
        result = subprocess.run(
            ["ssh", host.target, "~/.claude/scripts/lib/py",
             "~/.claude/scripts/herdr/herdr_sessions.py", "focus", shlex.quote(name)],
            capture_output=True, text=True, check=False, timeout=REMOTE_FOCUS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        print(f"herdr_sessions: {host.target}: remote focus timed out after {REMOTE_FOCUS_TIMEOUT} seconds",
              file=sys.stderr)
        return 1
    if result.returncode:
        reason = " ".join(result.stderr.split()) or "no error message"
        print(f"herdr_sessions: {host.target}: {reason}", file=sys.stderr)
        return 1
    shared = result.stdout.strip()
    if not shared:
        print(f"herdr_sessions: {host.target}: remote session is unknown", file=sys.stderr)
        return 1
    binary = herdr.herdr_binary()
    os.execvp(binary, [binary, "--remote", host.target, "--session", shared, "--remote-keybindings", "local"])


class LaunchOptions(argparse.Namespace):
    name: str | None = None
    cwd: str = ""
    session_id: str = ""
    config_dir: str = ""
    restore: bool = False
    prompt_file: str = ""
    attach: bool = False


def _tab_pane(name: str) -> str:
    """Find a member or native launch by its name, then prove its pane."""
    shared = herdr.shared_session()
    client = herdr.Herdr(shared)
    panes = client.panes()
    record = staff.initial_snapshot()
    entries = pane_launch.read(pane_launch.record_directory() / f"{shared}.json")
    references = pane_launch.named_references(name, record, entries)
    scan = client.scan_row_panes(record, [dict(pane) for pane in panes]) if record.rows else herdr.RowPaneScan({}, [])
    evidence = pane_launch.NativePaneEvidence(panes, scan)
    return next((str(pane["pane_id"]) for reference in references
                 for pane in pane_launch.reference_panes(reference, record, client, entries, evidence=evidence)), "")


def _attach(pane: str) -> None:
    client = herdr.Herdr(herdr.shared_session())
    try:
        client.focus_tab_of(pane)
    except (herdr_types.HerdrFailure, OSError) as error:
        print(f"herdr_sessions: focus failed: {error}", file=sys.stderr)
    os.execvp(client.binary, client.argv("client"))


def resume_owner(reference: str, record: staff.StaffSnapshot) -> staff.StaffRow | None:
    """Find the current owner of a session or of a pending takeover."""
    owner = record.by_member_reference(reference)
    if owner is not None:
        return owner
    try:
        _ = staff.native_id(reference)
    except staff.StaffRefused:
        return None
    from scripts.agents import stop_resume
    from scripts.agents.stop_results import shutdown_state_root

    for path in (shutdown_state_root() / "code-mode-openings").glob("*.json"):
        row = record.by_id(staff.StaffId(path.stem))
        if row is not None:
            pending = stop_resume.pending_director_opening(row)
            if (isinstance(pending, code_mode.PendingDirectorOpening) and reference in (pending.source, pending.session)):
                if owner is not None:
                    raise OSError(f"{reference}: several pending takeovers match")
                owner = row
    return owner


def _takeover_arguments(arguments: Sequence[str]) -> tuple[list[str], str]:
    """Separate the launch options from the caller's opening text."""
    list_flags = {
        "--tools", "--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools",
        "--mcp-config", "--add-dir",
    }
    value_flags = claude_flags.CLAUDE_VALUE_FLAGS | list_flags | {
        "--system-prompt", "--append-system-prompt", "--system-prompt-snapshot",
        "--system-prompt-file", "--append-system-prompt-file", "--agent", "--agents", "--fallback-model",
        "--setting-sources", "--debug-file", "--teammate-mode", "--worktree", "-w",
    }
    options: list[str] = []
    prompt: list[str] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        if argument == "--":
            prompt.extend(arguments[index:])
            break
        option, equals, _ = argument.partition("=")
        if argument.startswith("-"):
            options.append(argument)
            if (option in value_flags and not equals
                    and index < len(arguments) and not arguments[index].startswith("-")):
                options.append(arguments[index])
                index += 1
                if option in list_flags:
                    while index < len(arguments) and not arguments[index].startswith("-"):
                        options.append(arguments[index])
                        index += 1
        else:
            prompt.append(argument)
    return code_mode.fresh_arguments(options), " ".join(prompt)


def _require_saved_takeover_options(name: str, pending: code_mode.PendingDirectorOpening,
                                    options: list[str]) -> None:
    if not options:
        return
    saved = pending.saved_launch()
    if saved is not None:
        expected = saved.options if saved.caller_options is None else saved.caller_options
        if options == expected:
            return
    raise OSError(f"{name}: launch options differ from the pending takeover. "
                  + "To use the saved options, retry without launch options.")


def director_command(row: staff.StaffRow, record: staff.StaffSnapshot, arguments: list[str],
                     environment: dict[str, str], folder: Path
                     ) -> tuple[list[str], dict[str, str]] | code_mode.DirectorTakeoverStarted:
    """Apply the director's Code Mode policy to a direct Claude command."""
    from scripts.agents import pane_record, stop_resume

    parsed = claude_flags.parse_claude_flags(arguments)
    reference = parsed.value(claude_flags.RESUME_FLAGS)
    end = arguments.index("--") if "--" in arguments else len(arguments)
    options = arguments[:end]
    if row.kind not in ("unit", "showrunner") or "--fork-session" in options or code_mode.print_command(arguments):
        return arguments, environment
    if not reference:
        if parsed.values.keys() & claude_flags.RESUME_FLAGS:
            return arguments, environment
        if code_mode.continue_command(arguments):
            reference = row.current_session
    if reference and reference != row.current_session and resume_owner(reference, record) != row:
        return arguments, environment
    configuration = models_registry.optional_launch_snapshot(environment)
    mode = code_mode.member_mode(row, record, configuration)
    pending = stop_resume.pending_director_opening(row)
    if isinstance(pending, code_mode.PendingDirectorOpening):
        return _launch_direct_takeover(row, record, configuration, arguments, environment, folder,
                                       code_mode.ResumeConversation.CURRENT)
    switch: code_mode.CodeModeSwitch | code_mode.ResumeConversation | code_mode.TranscriptUnavailable = code_mode.ResumeConversation.CURRENT
    if reference:
        home = (row.home if isinstance(row.home, staff.SessionHome)
                else staff.SessionHome(Path(environment.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")))
        publication = pane_record.publication_for_session(row.current_session, record=record)
        saved = publication.entry["environment"] if publication is not None else None
        if isinstance(mode, staff.CodeMode):
            switch = code_mode.switch_for(row, home, mode, saved)
        else:
            mode = code_mode.resume_mode(row, row.current_session, saved, home.path)
    if isinstance(switch, code_mode.TranscriptUnavailable):
        raise OSError(f"{row.name}: {' '.join(switch.reason.splitlines())}")
    if isinstance(switch, code_mode.CodeModeSwitch):
        return _launch_direct_takeover(row, record, configuration, arguments, environment, folder, switch)
    if isinstance(mode, staff.CodeMode):
        configured = member_launch.configured_launch(row.id, worker_family="claude", configuration=configuration)
        if configured.account.tool != "claude":
            raise OSError(f"{row.name}: configured launch uses {configured.account.tool}")
        selected = accounts.configured_launch_environment(configured)
        evolved = code_mode.launch_environment(mode, environment)
        code_mode.ensure_launch({**evolved, **selected})
        return code_mode.director_arguments(arguments, row.name, resume=row.current_session if reference else ""), evolved
    return arguments, code_mode.launch_environment(mode, environment)


def _launch_direct_takeover(row: staff.StaffRow, record: staff.StaffSnapshot, configuration: models_registry.LaunchModelConfiguration,
                           arguments: list[str], environment: dict[str, str], folder: Path,
                           switch: code_mode.CodeModeSwitch | code_mode.ResumeConversation) -> code_mode.DirectorTakeoverStarted:
    from scripts.agents import stop_resume

    options, prompt = _takeover_arguments(arguments)
    with herdr.reboot_lock(), staff.row_operation(row.id):
        if staff.by_id(row.id) != row:
            raise OSError(f"{row.name}: the staff row changed before launch")
        pending = stop_resume.pending_director_opening(row)
        if isinstance(pending, code_mode.PendingDirectorOpening):
            if prompt and not pending.text.endswith("\n\n" + prompt):
                raise OSError(f"{row.name}: the pending takeover has different opening text")
            _require_saved_takeover_options(row.name, pending, options)
            resumed = stop_resume.resume(row.id, keep_workers=True)
            current = staff.by_id(row.id)
            if (isinstance(resumed, stop_resume.ClaudeUp) and current is not None
                    and current.current_session == resumed.session_id and resumed.session_id != pending.source):
                return code_mode.DirectorTakeoverStarted(resumed.session_id, resumed.pane_id)
            reason = resumed.reason if isinstance(resumed, stop_resume.ResumeFailed) else "takeover not confirmed"
            raise OSError(f"{row.name}: {reason}")
        if not isinstance(switch, code_mode.CodeModeSwitch):
            raise OSError(f"{row.name}: the saved takeover changed before launch")
        configured = member_launch.configured_launch(row.id, worker_family="claude", configuration=configuration)
        if configured.account.tool != "claude":
            raise OSError(f"{row.name}: configured launch uses {configured.account.tool}")
        selected = accounts.configured_launch_environment(configured)
        home = Path(selected["CLAUDE_CONFIG_DIR"])
        mode = staff.CodeMode()
        environment = {key: value for key, value in environment.items()
                       if not key.startswith(("HERDR_", "RELAUNCH_", "STAFF_"))
                       and key not in accounts.ACCOUNT_LAUNCH_VARIABLES | {accounts.LAUNCH_ACCOUNT_REQUEST}}
        environment = code_mode.launch_environment(mode, {**environment, **selected})
        code_mode.ensure_launch(environment)
        prepared = herdr.prepare_session_environment(row.current_session, str(folder), environment,
                                                     herdr.NO_ENVIRONMENT_REMOVALS)
        if isinstance(prepared, herdr.nix_env.Refused):
            raise OSError(prepared.reason)
        prepared = replace(prepared, env=code_mode.launch_environment(mode, {**prepared.env, **selected}),
                           unset_environment=prepared.unset_environment - {code_mode.CODE_MODE_ENV, *selected},
                           model_configuration=configuration)
        shared = herdr.shared_session()
        _ = herdr.restore_server(shared, 90_000, session_kind=herdr.security_session())
        return _start_takeover(row, record, prepared, options, home, switch, shared, configured,
                               caller_options=options, extra_prompt=prompt)


def _start_takeover(row: staff.StaffRow, record: staff.StaffSnapshot, prepared: herdr.PreparedAgentEnvironment,
                    arguments: list[str], home: Path, switch: code_mode.CodeModeSwitch, shared: str,
                    configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff, *,
                    caller_options: list[str], extra_prompt: str = "") -> code_mode.DirectorTakeoverStarted:
    from scripts.agents import pane_record, restart, stop_resume

    observed = herdr.read_conversation(row.current_session, "claude")
    if not isinstance(observed, herdr.StoppedConversation):
        reason = observed.reason if isinstance(observed, herdr.UnknownConversation) else "the old session still runs"
        raise OSError(f"{row.name}: {' '.join(reason.splitlines())}")
    publication = pane_record.publication_for_session(row.current_session, record=record)
    opening = stop_resume.code_mode_opening(row, record, prepared.directory, home, switch,
        source_pane=stop_resume.takeover_source_pane(publication), extra_prompt=extra_prompt)

    opening = code_mode.record_takeover_launch(opening, row, prepared.directory, arguments,
                                               caller_options=caller_options)
    destination = herdr.NewTab(herdr.row_workspace(row, record, row.name), row.name)
    launched = herdr.launch_prepared_agent(shared, destination, prepared, "claude",
        [*arguments, "-n", row.name], opening, 90_000, agent=row.current_session,
        agent_name=row.name, configured=configured)
    outcome = launched.outcome
    if not isinstance(outcome, herdr.PromptSubmitted) or outcome.publication_error is not None:
        detail = (outcome.publication_error if isinstance(outcome, herdr.PromptSubmitted)
                  else outcome.reason if isinstance(outcome, herdr.PromptNotSubmitted) else None)
        raise OSError(f"{row.name}: {detail or 'takeover not confirmed'}")
    saved = stop_resume.pending_director_opening(row)
    current = staff.by_id(row.id)
    if (not isinstance(saved, code_mode.PendingDirectorOpening) or current is None or current.current_session != saved.session
            or saved.source != row.current_session or saved.home != home):
        raise OSError(f"{row.name}: the takeover binding is unavailable")
    restart.finish_takeover_source(row, record, herdr.Herdr(shared), saved, launched.pane)
    saved.confirm()
    return code_mode.DirectorTakeoverStarted(saved.session, launched.pane)


def _launch(verb: str, arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"herdr_sessions.py {verb}")
    if verb == "start":
        _ = parser.add_argument("--name")
        _ = parser.add_argument("--cwd", default=os.getcwd())
    else:
        _ = parser.add_argument("name")
        _ = parser.add_argument("--session-id", required=True)
        _ = parser.add_argument("--cwd", required=True)
        _ = parser.add_argument("--config-dir", default="")
        _ = parser.add_argument("--restore", action="store_true")
        _ = parser.add_argument("--prompt-file", default="")
        _ = parser.add_argument("--attach", action="store_true")
    separator = arguments.index("--") if "--" in arguments else len(arguments)
    options = parser.parse_args(arguments[:separator], namespace=LaunchOptions())
    claude_arguments = arguments[separator + 1:]
    values = claude_flags.parse_claude_flags(claude_arguments).values
    session_kind = herdr.security_session()
    folder = Path(options.cwd).expanduser().resolve(strict=True)
    if not folder.is_dir():
        raise ValueError(f"{folder}: not a directory")
    if options.name is not None:
        _ = herdr.server_unit(options.name)
    record = staff.initial_snapshot()
    owner = (resume_owner(options.session_id, record) if verb == "resume"
             else record.unit_by_worktree(remote.local_machine(), folder))
    unset_variables = {"CLAUDE_CODE_OAUTH_TOKEN"}
    configured: member_launch.ConfiguredLaunch | member_launch.LaunchWithoutStaff = member_launch.LaunchWithoutStaff()
    if owner is not None and owner.kind != "session":
        if values.keys() & {"--model", "--effort"}:
            raise ValueError("Staff starts do not take --model or --effort. Use /set_model, then restart.")
        configured = member_launch.configured_launch(owner.id)
        if configured.account.tool != "claude":
            raise ValueError(f"{owner.name}: use the configured {configured.account.tool} launch")
        pane_environment = accounts.configured_launch_environment(configured)
        config_dir = Path(pane_environment["CLAUDE_CONFIG_DIR"])
    else:
        selected = accounts.account_for_unscoped_launch(
            dict(os.environ, CLAUDE_CONFIG_DIR=options.config_dir) if options.config_dir else os.environ)
        if isinstance(selected, accounts.LegacyHomeLaunch):
            config_dir = accounts.main_config_dir()
            pane_environment = {}
            unset_variables.update(account.NAMED_ACCOUNT_VARIABLES)
        else:
            config_dir = selected.dir
            pane_environment = account.named_account_environment(config_dir)
    opening: herdr.OpeningPrompt | herdr.NoOpeningPrompt = herdr.NoOpeningPrompt()
    if options.prompt_file:
        try:
            opening = herdr.OpeningPrompt(Path(options.prompt_file).read_text(),
                                          herdr.SessionTranscript(config_dir, options.session_id))
        except (OSError, UnicodeError) as error:
            print(f"herdr_sessions: {options.name}: prompt file is unreadable: {error}", file=sys.stderr)
    shared = herdr.shared_session()
    _ = herdr.restore_server(shared, SERVER_RESTORE_TIMEOUT_MS, session_kind=session_kind)
    panes = herdr.Herdr(shared).panes()
    entries = pane_launch.read(pane_launch.record_directory() / f"{shared}.json")
    opened = {pane["pane_id"] for pane in panes}
    taken = {row.name for row in record.rows}
    taken.update(entry["name"] for pane, entry in entries.items() if pane in opened and "staff_id" not in entry)
    taken.update(session["name"] for session in native_sessions.running_sessions()
                 if record.by_member_reference(session["sessionId"]) is None)
    name = options.name or next(candidate for candidate in (
        herdr.generated_session_name(folder.name, str(suffix)) for suffix in itertools.count(1))
        if candidate not in taken)
    if verb == "resume":
        caller_options = code_mode.fresh_arguments(claude_arguments)
        prepared = herdr.prepare_session_environment(options.session_id, str(folder), pane_environment,
                                                     frozenset(unset_variables))
        if isinstance(prepared, herdr.nix_env.Refused):
            raise herdr_types.HerdrFailure(prepared.reason)
        member = owner if "--autocompact" not in values else None
        is_director = owner is not None and owner.kind in ("unit", "showrunner")
        mode_setting: staff.CodeMode | staff.NoCodeMode | None = None
        configuration = None
        if is_director or member is not None or values.keys() & pane_launch.MODEL_FLAGS:
            configuration = models_registry.optional_launch_snapshot(prepared.env)
            prepared = replace(prepared, model_configuration=configuration)
            if owner is not None and is_director:
                mode_setting = code_mode.member_mode_setting(owner, record, configuration)
        with ExitStack() as locks:
            switch: code_mode.CodeModeSwitch | code_mode.ResumeConversation = code_mode.ResumeConversation.CURRENT
            if owner is not None and is_director:
                from scripts.agents import stop_resume

                pending = stop_resume.pending_director_opening(owner)
                if isinstance(mode_setting, staff.CodeMode) or isinstance(pending, code_mode.PendingDirectorOpening):
                    _ = locks.enter_context(herdr.reboot_lock())
                    _ = locks.enter_context(staff.row_operation(owner.id))
                    if staff.by_id(owner.id) != owner:
                        raise ValueError(f"{owner.name}: the staff row changed before launch")
                    pending = stop_resume.pending_director_opening(owner)
                if isinstance(pending, code_mode.PendingDirectorOpening):
                    if (isinstance(opening, herdr.OpeningPrompt) and opening.text
                            and not pending.text.endswith("\n\n" + opening.text)):
                        raise OSError(f"{owner.name}: the pending takeover has different opening text")
                    _require_saved_takeover_options(owner.name, pending, caller_options)
                    resumed = stop_resume.resume(owner.id, client=herdr.Herdr(shared))
                    current = staff.by_id(owner.id)
                    if (not isinstance(resumed, stop_resume.ClaudeUp) or current is None
                            or current.current_session != resumed.session_id or resumed.session_id == pending.source):
                        raise OSError(resumed.reason if isinstance(resumed, stop_resume.ResumeFailed) else "takeover not confirmed")
                    if options.attach:
                        _attach(resumed.pane_id)
                    return 0
            if member is not None and member.kind != "session":
                claude_arguments.extend(models_registry.compact_window_arguments(
                    member.kind, session_id=options.session_id, configuration=configuration))
            if owner is not None and is_director:
                from scripts.agents import pane_record

                home = owner.home if isinstance(owner.home, staff.SessionHome) else staff.SessionHome(config_dir)
                publication = pane_record.publication_for_session(owner.current_session, record=record)
                saved = publication.entry["environment"] if publication is not None else None
                if isinstance(mode_setting, staff.CodeMode):
                    reading = code_mode.switch_for(owner, home, mode_setting, saved)
                    if isinstance(reading, code_mode.TranscriptUnavailable):
                        raise OSError(" ".join(reading.reason.splitlines()))
                    switch = reading
                    mode = mode_setting
                else:
                    mode = code_mode.resume_mode(owner, owner.current_session, saved, home.path)
                if isinstance(mode, staff.CodeMode):
                    environment = code_mode.launch_environment(mode, prepared.env)
                    prepared = replace(prepared, env=environment, unset_environment=prepared.unset_environment - {code_mode.CODE_MODE_ENV})
                    code_mode.ensure_launch(environment)
                    claude_arguments = code_mode.fresh_arguments(claude_arguments)
                    name = owner.name
                elif isinstance(mode_setting, staff.NoCodeMode):
                    prepared = replace(prepared, env=code_mode.launch_environment(mode, prepared.env),
                                       unset_environment=prepared.unset_environment | {code_mode.CODE_MODE_ENV})
            if owner is not None and isinstance(switch, code_mode.CodeModeSwitch):
                extra_prompt = opening.text if isinstance(opening, herdr.OpeningPrompt) else ""
                started = _start_takeover(owner, record, prepared, claude_arguments, config_dir, switch, shared,
                                          configured, caller_options=caller_options, extra_prompt=extra_prompt)
                if options.attach:
                    _attach(started.pane)
                return 0
            else:
                identity = owner.current_session if owner is not None and is_director else options.session_id
                claude_arguments.extend(["--resume", identity, "-n", name])
                launched = herdr.launch_prepared_agent(shared, herdr.NewTab(name, name), prepared,
                    kind="claude", agent=name, agent_arguments=claude_arguments, opening=opening, timeout_ms=90_000,
                    configured=configured)
    elif owner is not None and owner.kind == "unit":
        prepared = herdr.prepare_session_environment("", str(folder), pane_environment, frozenset(unset_variables))
        if isinstance(prepared, herdr.nix_env.Refused):
            raise herdr_types.HerdrFailure(prepared.reason)
        configuration = models_registry.optional_launch_snapshot(prepared.env)
        start_mode = code_mode.member_mode_setting(owner, record, configuration)
        if isinstance(start_mode, staff.CodeMode):
            environment = code_mode.launch_environment(start_mode, prepared.env)
            code_mode.ensure_launch(environment)
            claude_arguments = code_mode.fresh_arguments(claude_arguments)
            prepared = replace(prepared, env=environment,
                               unset_environment=prepared.unset_environment - {code_mode.CODE_MODE_ENV})
        elif isinstance(start_mode, staff.NoCodeMode):
            prepared = replace(prepared, env=code_mode.launch_environment(start_mode, prepared.env),
                               unset_environment=prepared.unset_environment | {code_mode.CODE_MODE_ENV})
        claude_arguments.extend(["-n", name])
        launched = herdr.launch_prepared_agent(shared, herdr.NewTab(name, name), prepared,
            kind="claude", agent=name, agent_arguments=claude_arguments, opening=opening, timeout_ms=90_000,
            configured=configured)
    else:
        claude_arguments.extend(["-n", name])
        launched = herdr.launch_agent(shared, name, name, str(folder), pane_environment,
            kind="claude", agent=name, agent_arguments=claude_arguments, opening=opening, timeout_ms=90_000,
            unset_environment=frozenset(unset_variables), configured=configured)
    if isinstance(launched, herdr.nix_env.Refused):
        raise herdr_types.HerdrFailure(launched.reason)
    pane, outcome = launched.pane, launched.outcome
    if isinstance(outcome, herdr.AgentNotStarted):
        raise herdr_types.HerdrFailure(outcome.reason)
    if isinstance(opening, herdr.OpeningPrompt) and not isinstance(outcome, herdr.PromptSubmitted):
        reason = outcome.reason if isinstance(outcome, herdr.PromptNotSubmitted) else "launcher supplied no submit proof"
        print(f"herdr_sessions: {name}: opening prompt not submitted: {reason}", file=sys.stderr)
    if verb == "start" or options.attach:
        _attach(pane)
    return 0


def _claude_name(owner: pane_launch.ProvedPaneConversation) -> str:
    if owner.kind != "claude":
        return ""
    record = read_session(sessions_dir() / f"{owner.pid}.json")
    if (isinstance(record, UnreadableSessionRecord) or record["pid"] != owner.pid
            or record["sessionId"] != owner.identity or not live_session(record)):
        return ""
    return record["name"]


def _list_panes(client: herdr.Herdr, membership: staff.StaffSnapshot) -> None:
    classifier = herdr.UnitTabClassifier(membership)
    loaded = display_names.runtime_names()
    showrunner_name = loaded.job("showrunner") if isinstance(loaded, display_names.Names) else "unknown"
    documents = {runner["doc"] for runner in require_complete(registered_showrunners(membership=membership))}
    showrunner_ids = {row.id for row in membership.find(kind="showrunner")
                      if isinstance(row.doc, (staff.LiveDoc, staff.WrappedDoc)) and str(row.doc.path) in documents}
    for row in client.panes():
        pane = row["pane_id"]
        title = row.get("label") or pane
        try:
            info = client.result("pane", "process-info", "--pane", pane).get("process_info")
            owner = herdr.foreground_pane_conversation(info, row)
        except (herdr_types.HerdrFailure, OSError, ValueError, subprocess.SubprocessError):
            print(f"{title}\tunknown\t")
            continue
        role, name = "standalone", ""
        if isinstance(owner, pane_launch.ProvedPaneConversation):
            unit = classifier.classify(owner)
            member = membership.by_current_session(owner.identity)
            if isinstance(unit, herdr.UnitTab):
                role = f"unit {unit.parent.name}/{unit.row.name}"
            elif member is not None and member.id in showrunner_ids:
                role = showrunner_name
            name = _claude_name(owner)
        print(f"{title}\t{role}\t{name}")


def _main(argv: list[str]) -> int:
    if argv[1:] in (["--help"], ["-h"]):
        print(USAGE + "\n\nlist --on <host>: list herdr sessions on that host over SSH."
              + "\nattach-remote <host> <name>: attach to that host's herdr session.")
        return 0
    remote_list = len(argv) == 4 and argv[1:3] == ["list", "--on"]
    remote_attach = len(argv) == 4 and argv[1] == "attach-remote" and bool(argv[3])
    if remote_list or remote_attach:
        target = argv[3] if remote_list else argv[2]
        try:
            host = RemoteHost(target)
        except ValueError as error:
            print(f"herdr_sessions: {error}", file=sys.stderr)
            return 2
        if remote_list:
            return _remote_list(host)
        try:
            return _attach_remote(host, argv[3])
        except OSError as error:
            print(f"herdr_sessions: {host.target}: attach failed: {' '.join(str(error).split())}", file=sys.stderr)
            return 1
    if len(argv) > 1 and argv[1] in ("start", "resume"):
        try:
            return _launch(argv[1], argv[2:])
        except herdr.RebootLockBusy as error:
            print(error, file=sys.stderr)
            return 1
        except (herdr_types.HerdrFailure, OSError, ValueError, staff.StaffRefused) as error:
            print(f"herdr_sessions: {error}", file=sys.stderr)
            return 1
    if argv[1:] not in (["list"], ["sort-tabs"]) and not (len(argv) == 3 and argv[1] in ("attach", "focus") and argv[2]):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        shared = herdr.shared_session()
        if not any(session["name"] == shared for session in herdr.live_sessions()):
            if argv[1] == "list":
                return 0
            _ = herdr.restore_server(shared, SERVER_RESTORE_TIMEOUT_MS, session_kind=herdr.security_session())
        if argv[1] == "sort-tabs":
            for label in herdr.Herdr(shared).sort_tabs().labels:
                print(f"herdr_sessions: {label}: tab with several panes; order kept")
            return 0
        if argv[1] in ("attach", "focus"):
            panes = herdr.Herdr(shared).panes()
            name = argv[2]
            pane = _tab_pane(name)
            if not pane:
                names = ", ".join(sorted({row.get("label") or row["pane_id"] for row in panes})) or "none"
                print(f"herdr_sessions: no tab named {name} in herdr session {shared}; open tabs: {names}",
                      file=sys.stderr)
                return 1
            if argv[1] == "focus":
                herdr.Herdr(shared).focus_tab_of(pane)
                print(shared)
                return 0
            _attach(pane)
        with herdr.observation_snapshot():
            _list_panes(herdr.Herdr(shared), staff.initial_snapshot())
        return 0
    except herdr.RebootLockBusy as error:
        print(error, file=sys.stderr)
        return 1
    except (herdr_types.HerdrFailure, OSError) as error:
        print(f"herdr_sessions: {error}", file=sys.stderr)
        return 3


def main(argv: list[str]) -> int:
    try:
        return _main(argv)
    except KeyboardInterrupt:
        print("herdr_sessions: stopped", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
