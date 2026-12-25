#!/usr/bin/env python3
"""Publish a proved change of conversation in one native process before ordinary launch recording."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import os
import subprocess
import sys
import time
from typing import cast

from scripts.agents import pane_record, remote
from scripts.herdr import herdr_types, pane_launch, pane_reader
from scripts.lib.agent_program import is_codex_process
from scripts.message import sessions
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind


def rebind_copy(row: staff.StaffRow, *, entries: Mapping[str, pane_record.PaneLaunch] | None = None,
                reports: Mapping[str, str | None] | None = None) -> staff.StaffRow:
    """Follow a Claude copy only in the same staffed pane and process."""
    from scripts.herdr import herdr

    host = herdr.shared_session()
    if entries is None:
        try:
            entries = pane_record.read_strict(host)
        except (OSError, ValueError):
            return row
    entry = max((item for item in entries.values() if item.get("staff_id") == row.id),
                key=lambda item: item["written_at"], default=None)
    if entry is None or entry.get("ended"):
        return row
    pid = entry.get("pid")
    started = entry.get("proc_start")
    if not pid or not started:
        return row
    try:
        raw = pane_reader.decode_object((sessions.sessions_dir() / f"{pid}.json").read_text(), "Claude registry")
    except (OSError, UnicodeError, herdr_types.HerdrFailure):
        return row
    session = sessions.parse_session(raw)
    if (isinstance(session, sessions.UnreadableSessionRecord) or session["pid"] != pid
            or session.get("procStart") != started):
        return row
    pane = entry["pane_id"]
    current = session["sessionId"] == row.current_session
    former: set[str] = set()
    if current:
        if reports is not None and reports.get(pane) in (None, row.current_session):
            return row
    else:
        # Only the raw registry keeps the former session IDs that prove a staff change.
        history = raw.get("formerNames")
        if not isinstance(history, list):
            return row
        former = {value for item in cast(list[object], history) if isinstance(item, dict)
                  and isinstance(value := cast(dict[str, object], item).get("sessionId"), str) and value}
        if row.current_session not in former:
            return row
    info = pane_reader.session_socket_request(host, "pane.process_info", pane_id=pane)
    owner = pane_reader.foreground_pane_owner(pane_reader.json_object(info.get("process_info"), "Claude pane"))
    if (not isinstance(owner, pane_reader.ProvedClaudeForeground) or owner.pid != pid
            or sessions.process_start(pid) != started or staff.runtime_id(pid) != session["sessionId"]):
        return row
    native = staff.native_id(session["sessionId"])
    changed = row
    if not current:
        start = staff.NativeOwnerStart("claude", remote.local_machine(), datetime.now(timezone.utc))
        changed = staff.update_current_session(row.current_session, native, expected_owner=row, owner_start=start)
    try:
        client = herdr.Herdr(host)
        if reports is None:
            reports = {item["pane_id"]: item["session_id"] for item in client.panes()}
        reported = reports.get(pane)
        if reported == native or (current and not reported) or (not current and reported and reported not in former):
            return changed
        _ = client.run("pane", "report-agent-session", pane, "--source", "herdr:claude",
                       "--agent", "claude", "--agent-session-id", native,
                       "--seq", str(time.time_ns()), "--session-start-source", "resume")
        herdr.forget_pane_evidence(client.session, pane)
        verified = client.pane_row(pane)
        if isinstance(verified, pane_reader.NoPane) or verified["session_id"] != native:
            raise herdr_types.HerdrFailure(f"{pane} did not report the current session ID")
        _ = client.retitle_row(row.id)
    except (OSError, ValueError, subprocess.SubprocessError, herdr_types.HerdrFailure, staff.StaffRefused) as error:
        print(f"{row.name}: Herdr copy repair failed: {' '.join(str(error).splitlines())}", file=sys.stderr)
    return changed


@dataclass(frozen=True)
class ClaudeIdentityHandoff:
    """One exact live Claude process proves both ends of a clear."""

    pid: int
    process_start: str
    old_id: staff.StaffId
    new_id: staff.StaffId


@dataclass(frozen=True)
class ClaudeLaunchObservation:
    """An ancestor process has this retained launch observation."""

    pid: int
    entry: pane_launch.PaneLaunch


class MissingClaudeLaunch(Enum):
    MISSING = "no ancestor has a retained launch observation"


@dataclass(frozen=True)
class StaleClaudeLaunch:
    """An ancestor pid has a launch observation from another generation."""

    entry: pane_launch.PaneLaunch


def _launch_observation(host: str) -> ClaudeLaunchObservation | MissingClaudeLaunch | StaleClaudeLaunch:
    entries = pane_record.read_strict(host).values()
    pid = os.getppid()
    stale: StaleClaudeLaunch | MissingClaudeLaunch = MissingClaudeLaunch.MISSING
    for depth in range(pane_record.ANCESTOR_LIMIT):
        del depth
        matches = [entry for entry in entries if entry.get("pid") == pid]
        if matches:
            started = sessions.process_start(pid)
            matching_generation = [entry for entry in matches if entry.get("proc_start") == started]
            if started and matching_generation:
                entry = max(matching_generation, key=lambda entry: entry["written_at"])
                return ClaudeLaunchObservation(pid, entry)
            if isinstance(stale, MissingClaudeLaunch):
                stale = StaleClaudeLaunch(max(matches, key=lambda entry: entry["written_at"]))
        if pid <= 1:
            break
        pid = pane_record.process_parent(pid)
    return stale


def prove(payload: Mapping[str, object], environment: Mapping[str, str]) -> ClaudeIdentityHandoff:
    pane = environment.get("HERDR_PANE_ID", "")
    host = environment.get("HERDR_SESSION", "")
    if environment.get("HERDR_ENV") != "1" or not pane or not host:
        raise staff.StaffRefused("clear: exact herdr pane evidence is missing")
    observed = _launch_observation(host)
    if isinstance(observed, MissingClaudeLaunch):
        raise staff.StaffRefused("clear: old launch observation is missing")
    if isinstance(observed, StaleClaudeLaunch):
        raise staff.StaffRefused("clear: Claude process start time differs from the launch observation")
    pid, entry = observed.pid, observed.entry
    recorded_start = entry.get("proc_start")
    started = sessions.process_start(pid)
    if not started or started != recorded_start:
        raise staff.StaffRefused("clear: Claude process start time differs from the launch observation")
    raw = payload.get("session_id")
    if not isinstance(raw, str):
        raise staff.StaffRefused("clear: hook session_id is missing")
    record = staff.initial_snapshot()
    reference = pane_launch.launch_reference(entry, record)
    old = (record.rows_by_id[reference.id].current_session if isinstance(reference, pane_launch.StaffLaunchReference)
           else staff.native_id(reference.session))
    current = staff.runtime_id(pid)
    if payload.get("hook_event_name") == "SessionEnd":
        if payload.get("reason") != "clear" or raw != old:
            raise staff.StaffRefused("clear: SessionEnd does not prove the old identity")
        # This observation is read only; no handoff journal or pane write.
        return ClaudeIdentityHandoff(pid, started, old, staff.native_id(current))
    if payload.get("source") != "clear" or raw != current:
        raise staff.StaffRefused("clear: SessionStart and registry identities differ")
    if sessions.process_start(pid) != started:
        raise staff.StaffRefused("clear: Claude process changed during observation")
    return ClaudeIdentityHandoff(pid, started, old, staff.native_id(raw))


class ClearIdentityResult(Enum):
    """Whether ordinary launch recording may run after identity handling."""

    NOT_CLEAR = "not clear"
    UNSTAFFED = "no membership to update"
    STAFFED = "staff owns the current conversation"


def _publish_thread(record: staff.StaffSnapshot, family: staff.NativeFamily, old: staff.StaffId,
                    new: staff.StaffId) -> None:
    """Give the member the new conversation and keep the review messages of the old one."""
    from scripts.message import review_hold

    owner = record.by_current_session(old)
    recorded = owner is None or old == new or review_hold.remember_legacy_hold_owner(owner.id, old)
    if owner is not None and isinstance(owner.ownership, staff.RecordedOwnership):
        start = staff.NativeOwnerStart(family, remote.local_machine(), datetime.now(timezone.utc))
        current_owner = staff.update_current_session(old, new, expected_owner=owner, owner_start=start)
    else:
        current_owner = staff.update_current_session(old, new)
    if not recorded:
        review_hold.release_after_unrecorded_clear(current_owner, old)


def _codex_ancestor() -> int | None:
    """Find the nearest Codex process above the hook. A Codex that a director starts is not the director."""
    pid = os.getppid()
    for _ in range(pane_record.ANCESTOR_LIMIT):
        if pid <= 1:
            return None
        if is_codex_process(pane_record.process_arguments(pid)):
            return pid
        pid = pane_record.process_parent(pid)
    return None


def follow_codex_thread(payload: Mapping[str, object], environment: Mapping[str, str], *, live_only: bool) -> None:
    """Give a director's row the new thread after /new or /clear in the pane of its Codex process.

    The launch record of the pane names the member, the process and its start time. The hook must run
    below that same process. `STAFF_ID`, when the launch set it, must name the same member.
    A program change fences the row and then writes the new conversation itself.
    """
    from scripts.lib import models_registry

    session, pane = payload.get("session_id"), environment.get("HERDR_PANE_ID", "")
    if (payload.get("hook_event_name") != "SessionStart" or payload.get("source") not in ("startup", "clear")
            or "agent_id" in payload or environment.get("HERDR_ENV") != "1" or not pane
            or not isinstance(session, str) or not session):
        return
    entry = pane_record.read_strict(environment.get("HERDR_SESSION") or "default").get(pane)
    if entry is None or entry.get("ended"):
        return
    pid, started = entry.get("pid"), entry.get("proc_start")
    if not pid or not started or _codex_ancestor() != pid or sessions.process_start(pid) != started:
        return
    record = staff.initial_snapshot()
    reference = pane_launch.launch_reference(entry, record)
    row = record.by_id(reference.id) if isinstance(reference, pane_launch.StaffLaunchReference) else None
    if (row is None or base_kind(row.kind) not in ("unit", "showrunner") or live_only and is_test_kind(row.kind)
            or record.by_current_session(session) is not None
            or isinstance(row.ownership, staff.RecordedOwnership) and row.ownership.fenced
            or models_registry.conversation_family(row) != "codex"):
        return
    mark = environment.get("STAFF_ID")
    if mark and mark != row.id:
        raise staff.StaffRefused(f"new Codex thread: STAFF_ID {mark} and the launch of pane {pane} name different members")
    _publish_thread(record, "codex", row.current_session, staff.native_id(session))


def handle(payload: Mapping[str, object], environment: Mapping[str, str]) -> ClearIdentityResult:
    if payload.get("source") != "clear" and payload.get("reason") != "clear":
        return ClearIdentityResult.NOT_CLEAR
    if environment.get("HERDR_ENV") != "1":
        return ClearIdentityResult.UNSTAFFED
    record = staff.initial_snapshot()
    raw = payload.get("session_id")
    row = record.by_current_session(raw) if isinstance(raw, str) else None
    if payload.get("hook_event_name") == "SessionEnd" and row is None:
        return ClearIdentityResult.UNSTAFFED
    if not record.rows:
        return ClearIdentityResult.UNSTAFFED
    observation = _launch_observation(environment.get("HERDR_SESSION", ""))
    previous = None
    if isinstance(observation, (ClaudeLaunchObservation, StaleClaudeLaunch)):
        reference = pane_launch.launch_reference(observation.entry, record)
        if isinstance(reference, pane_launch.StaffLaunchReference):
            previous = record.by_id(reference.id)
    if row is None and previous is None:
        return ClearIdentityResult.UNSTAFFED
    proof = prove(payload, environment)
    if payload.get("hook_event_name") != "SessionEnd":
        try:
            _publish_thread(record, "claude", proof.old_id, proof.new_id)
        except staff.StaffNotFound:
            current = staff.initial_snapshot()
            if current.by_current_session(proof.old_id) is None and current.by_current_session(proof.new_id) is None:
                return ClearIdentityResult.UNSTAFFED
            raise
    return ClearIdentityResult.STAFFED


def main() -> int:
    try:
        raw = cast(object, json.loads(sys.stdin.read()))
        if not isinstance(raw, dict):
            raise staff.StaffRefused("hook input must be an object")
        _ = handle(cast(dict[str, object], raw), os.environ)
        return 0
    except (OSError, ValueError, staff.StaffRefused, staff.StaffNotFound) as error:
        print(f"staff identity: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
