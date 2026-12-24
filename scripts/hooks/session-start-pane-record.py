#!/usr/bin/env python3
"""SessionStart hook: record the Claude launch of the herdr pane this session runs in.

The entry is what a restore needs to resume the pane on its own account: see
`scripts/agents/pane_record.py`. The staff update also runs outside Herdr.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TypedDict, cast
from collections.abc import Callable, Mapping

from scripts.production.development_roles import base_kind
from scripts.agents import code_mode, pane_record  # noqa: E402
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch
from scripts.lib import claude_flags
from scripts.production import session_staff, staff  # noqa: E402
from scripts.hooks import staff_session_identity, staff_start  # noqa: E402


class HookInput(TypedDict, total=False):
    session_id: str
    cwd: str
    source: str
    native_family: str


def _check_pane_owner(session: str, pane: str) -> pane_reader.ProvedClaudeForeground:
    """Check ownership before the hook changes staff or launch records."""
    info = pane_reader.session_socket_request(session, "pane.process_info", pane_id=pane).get("process_info")
    owner = pane_reader.foreground_pane_owner(pane_reader.json_object(info, "Claude hook process info"))
    if isinstance(owner, pane_reader.UnprovedForegroundOwner):
        raise herdr_types.HerdrFailure(owner.reason)
    if not isinstance(owner, pane_reader.ProvedClaudeForeground):
        raise herdr_types.HerdrFailure("the pane has no proved Claude owner")
    return owner


def _caller_arguments(owner: pane_reader.ProvedClaudeForeground) -> list[str]:
    """Read the nearest Claude ancestor and require the proved PID."""
    pid = os.getppid()
    for _ in range(pane_record.ANCESTOR_LIMIT):
        if pid <= 1:
            break
        arguments = pane_record.process_arguments(pid)
        if not arguments:
            return []
        if herdr.is_claude_process(arguments):
            if pid == owner.pid:
                return arguments
            break
        pid = pane_record.process_parent(pid)
    raise herdr_types.HerdrFailure("the hook is outside the proved Claude launch")


def _record_codex(payload: HookInput, pane: str, environment: Mapping[str, str]) -> None:
    session_id = payload.get("session_id", "")
    if not session_id:
        print("session launch observation: Codex SessionStart has no session ID", file=sys.stderr)
        return
    session = environment.get("HERDR_SESSION") or "default"
    client = herdr.Herdr(session)
    info = client.result("pane", "process-info", "--pane", pane).get("process_info")
    owner = pane_reader.foreground_pane_owner(pane_reader.json_object(info, "Codex hook process info"))
    if not isinstance(owner, pane_reader.ProvedCodexForeground):
        print("session launch observation: the pane has no proved Codex owner", file=sys.stderr)
        return
    pid = os.getppid()
    for _ in range(pane_record.ANCESTOR_LIMIT):
        if pid <= 1:
            print("session launch observation: the hook is outside the proved Codex launch", file=sys.stderr)
            return
        if pid == owner.pid:
            break
        pid = pane_record.process_parent(pid)
    else:
        print("session launch observation: the Codex ancestor search reached its limit", file=sys.stderr)
        return
    pane_row = client.pane_row(pane)
    if isinstance(pane_row, pane_reader.NoPane):
        print("session launch observation: the Codex pane row is absent", file=sys.stderr)
        return
    try:
        native = pane_reader.read_foreground_pane_owner(owner, pane_row)
    except pane_reader.CodexPaneStarting:
        if payload.get("source") != "startup":
            print("session launch observation: Codex has not reported its session ID", file=sys.stderr)
            return
        # The proved fresh process called SessionStart before Herdr reported its identity.
        native = pane_reader.native_process(owner.pid, "codex", staff.native_id(session_id))
    if native.current_identity != session_id:
        print("session launch observation: the Codex session ID differs from the pane owner", file=sys.stderr)
        return
    launch = pane_record.launch(pane, session_id, payload.get("cwd") or os.getcwd(),
                                {**environment, **native.environment}, owner.arguments, kind="codex")
    launch["pid"] = owner.pid
    launch["proc_start"] = native.started
    pane_record.write(session, session_staff.record_membership(launch))


def restore_private_claude_role() -> None:
    import io
    import runpy

    from scripts.hooks.direct_run import active_run

    source = sys.stdin
    payload = cast(object, json.load(source))
    if isinstance(payload, dict):
        fields = cast(dict[str, object], payload)
        session = fields.get("session_id")
        if fields.get("source") == "compact" and isinstance(session, str) and session:
            row = staff.local_by_current_session(session)
            if row is not None and base_kind(row.kind) == "unit" and isinstance(row.run, staff.OpenRun) and active_run(session) is None:
                # Restore the unit instructions for a session with no active run.
                fields["source"] = ""
    restore = runpy.run_path(str(Path(__file__).with_name("session-start-direct-resume.py")))
    main = cast(Callable[[], None], restore["main"])
    try:
        sys.stdin = io.StringIO(json.dumps(payload))
        main()
    finally:
        sys.stdin = source


def main() -> None:
    if sys.argv[1:] == ["--restore-role"]:
        # A context hook can fail without interrupting the session.
        try:
            restore_private_claude_role()
        except Exception:
            pass
        return
    environment = dict(os.environ)
    raw = cast(object, json.load(sys.stdin))
    if not isinstance(raw, dict):
        return
    fields = cast(dict[str, object], raw)
    session_id = fields.get("session_id")
    codex = fields.get("native_family") == "codex"
    if not codex and isinstance(session_id, str) and session_id:
        staff_start.record_hook_start(session_id, "claude")
    payload = cast(HookInput, cast(object, fields))
    try:
        _record_pane(payload, environment, codex)
    finally:
        if isinstance(session_id, str) and session_id:
            try:
                from scripts.production import session_work
                context = session_work.text(staff.local_by_current_session(session_id))
                if context:
                    print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart",
                                                             "additionalContext": context}}))
            except Exception:
                # A session without a readable staff row has no work context.
                pass


def _record_pane(payload: HookInput, environment: dict[str, str], codex: bool) -> None:
    session_id = payload.get("session_id")
    pane_id = environment.get("HERDR_PANE_ID", "")
    if environment.get("HERDR_ENV") != "1" or not pane_id:
        return
    if codex:
        try:
            _record_codex(payload, pane_id, environment)
        except (herdr_types.HerdrFailure, OSError, ValueError, IndexError, staff.StaffRefused,
                subprocess.SubprocessError) as error:
            print(f"session launch observation: {error}", file=sys.stderr)
        return
    session = environment.get("HERDR_SESSION") or "default"
    try:
        owner = _check_pane_owner(session, pane_id)
        arguments = _caller_arguments(owner)
    except (herdr_types.HerdrFailure, OSError, ValueError, IndexError, subprocess.SubprocessError) as error:
        print(f"session launch observation: {error}", file=sys.stderr)
        return
    if not arguments:
        print("cannot read Claude arguments; retained launch stays unchanged", file=sys.stderr)
        return
    fork_name = environment.get(pane_launch.CLAUDE_FORK_NAME_ENV)
    if fork_name and "--fork-session" in arguments and payload.get("source") != "clear":
        launch_arguments = claude_flags.parse_claude_arguments(arguments)
        if launch_arguments.value(pane_launch.NAME_FLAGS) == fork_name:
            return
    identity = staff_session_identity.handle(cast(Mapping[str, object], payload), environment)
    if identity is staff_session_identity.ClearIdentityResult.STAFFED:
        return
    if not isinstance(session_id, str) or not session_id:
        return
    if "-p" in arguments or "--print" in arguments:
        return
    # The payload folder follows a cd in the shell tool; the proved process keeps its launch folder.
    folder = owner.cwd if isinstance(owner.cwd, str) and owner.cwd else payload.get("cwd") or os.getcwd()
    launch = pane_record.launch(pane_id, session_id, folder, code_mode.observed_environment(environment), arguments)
    if staff.runtime_id(owner.pid) == session_id:
        from scripts.message import sessions
        started = sessions.process_start(owner.pid)
        if started:
            launch["pid"] = owner.pid
            launch["proc_start"] = started
    pane_record.write(session, session_staff.record_membership(launch))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"session launch observation: {error}", file=sys.stderr)
        sys.exit(2)
    sys.exit(0)
