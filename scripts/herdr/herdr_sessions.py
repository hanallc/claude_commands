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
    owner = (record.by_member_reference(options.session_id) if verb == "resume"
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
            raise OSError(f"{options.name}: prompt file is unreadable: {error}") from error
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
        prepared = herdr.prepare_session_environment(options.session_id, str(folder), pane_environment,
                                                     frozenset(unset_variables))
        if isinstance(prepared, herdr.nix_env.Refused):
            raise herdr_types.HerdrFailure(prepared.reason)
        member = owner if "--autocompact" not in values else None
        is_director = owner is not None and owner.kind in ("unit", "showrunner")
        mode: staff.CodeMode | staff.NoCodeMode = staff.NoCodeMode()
        if is_director or member is not None or values.keys() & pane_launch.MODEL_FLAGS:
            configuration = models_registry.optional_launch_snapshot(prepared.env)
            prepared = replace(prepared, model_configuration=configuration)
            if owner is not None and is_director:
                mode = code_mode.member_mode(owner, record, configuration)
            if member is not None and member.kind != "session":
                claude_arguments.extend(models_registry.compact_window_arguments(
                    member.kind, session_id=options.session_id, configuration=configuration))
        with ExitStack() as locks:
            switch: code_mode.CodeModeSwitch | code_mode.ResumeConversation = code_mode.ResumeConversation.CURRENT
            if owner is not None and is_director:
                from scripts.agents import stop_resume

                pending = stop_resume.pending_director_opening(owner)
                if isinstance(mode, staff.CodeMode) or isinstance(pending, code_mode.PendingDirectorOpening):
                    _ = locks.enter_context(herdr.reboot_lock())
                    _ = locks.enter_context(staff.row_operation(owner.id))
                    if staff.by_id(owner.id) != owner:
                        raise ValueError(f"{owner.name}: the staff row changed before launch")
                    pending = stop_resume.pending_director_opening(owner)
                if isinstance(pending, code_mode.PendingDirectorOpening):
                    if (isinstance(opening, herdr.OpeningPrompt) and opening.text
                            and not pending.text.endswith("\n\n" + opening.text)):
                        raise OSError(f"{owner.name}: the pending takeover has different opening text")
                    resumed = stop_resume.resume(owner.id, client=herdr.Herdr(shared))
                    if not isinstance(resumed, stop_resume.ClaudeUp):
                        raise OSError(resumed.reason if isinstance(resumed, stop_resume.ResumeFailed) else "takeover not confirmed")
                    if options.attach:
                        _attach(resumed.pane_id)
                    return 0
                if isinstance(mode, staff.CodeMode):
                    home = owner.home if isinstance(owner.home, staff.SessionHome) else staff.SessionHome(config_dir)
                    reading = code_mode.switch_for(owner, home, mode)
                    if isinstance(reading, code_mode.TranscriptUnavailable):
                        raise OSError(" ".join(reading.reason.splitlines()))
                    switch = reading
                    environment = code_mode.launch_environment(mode, prepared.env)
                    prepared = replace(prepared, env=environment, unset_environment=prepared.unset_environment - {code_mode.CODE_MODE_ENV})
                    code_mode.ensure_launch(environment)
                    claude_arguments = code_mode.fresh_arguments(claude_arguments)
                    name = owner.name
            if owner is not None and isinstance(switch, code_mode.CodeModeSwitch):
                from scripts.agents import pane_record, stop_resume

                observed = herdr.read_conversation(owner.current_session, "claude")
                if not isinstance(observed, herdr.StoppedConversation):
                    reason = observed.reason if isinstance(observed, herdr.UnknownConversation) else "the old session still runs"
                    raise ValueError(f"{owner.name}: {' '.join(reason.splitlines())}")
                publication = pane_record.publication_for_session(owner.current_session, record=record)
                source = stop_resume.takeover_source_pane(publication)
                extra_prompt = opening.text if isinstance(opening, herdr.OpeningPrompt) else ""
                opening = stop_resume.code_mode_opening(owner, record, folder, config_dir, switch,
                                                        source_pane=source, extra_prompt=extra_prompt)
                claude_arguments.extend(code_mode.launch_form(mode, name, remote_control=False))
                destination = herdr.NewTab(herdr.row_workspace(owner, record, name), name)
                launched = herdr.launch_prepared_agent(shared, destination, prepared, "claude", claude_arguments,
                    opening, 90_000, agent=owner.current_session, agent_name=name, configured=configured)
                if not isinstance(launched.outcome, herdr.PromptSubmitted) or launched.outcome.publication_error is not None:
                    outcome = launched.outcome
                    reason = outcome.reason if isinstance(outcome, herdr.PromptNotSubmitted) else "takeover not confirmed"
                    raise OSError(outcome.publication_error if isinstance(outcome, herdr.PromptSubmitted)
                                  and outcome.publication_error is not None else reason)
                pending = stop_resume.pending_director_opening(owner)
                if not isinstance(pending, code_mode.PendingDirectorOpening):
                    raise OSError(f"{owner.name}: the takeover session binding is unavailable")
                pending.confirm()
            else:
                identity = owner.current_session if owner is not None and isinstance(mode, staff.CodeMode) else options.session_id
                claude_arguments.extend(["--resume", identity, "-n", name])
                launched = herdr.launch_prepared_agent(shared, herdr.NewTab(name, name), prepared,
                    kind="claude", agent=name, agent_arguments=claude_arguments, opening=opening, timeout_ms=90_000,
                    configured=configured)
    elif owner is not None and owner.kind == "unit":
        prepared = herdr.prepare_session_environment("", str(folder), pane_environment, frozenset(unset_variables))
        if isinstance(prepared, herdr.nix_env.Refused):
            raise herdr_types.HerdrFailure(prepared.reason)
        configuration = models_registry.optional_launch_snapshot(prepared.env)
        mode = code_mode.member_mode(owner, record, configuration)
        environment = code_mode.launch_environment(mode, prepared.env)
        unset = prepared.unset_environment
        if isinstance(mode, staff.CodeMode):
            code_mode.ensure_launch(environment)
            claude_arguments = code_mode.fresh_arguments(claude_arguments)
            unset -= {code_mode.CODE_MODE_ENV}
        else:
            unset |= {code_mode.CODE_MODE_ENV}
        prepared = replace(prepared, env=environment, unset_environment=unset, model_configuration=configuration)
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
