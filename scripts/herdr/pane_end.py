"""Close a worker or consultation pane when its agent process ends (List 2966).

The pane shell starts this in the background after the agent command returns.
An account move or a restart holds the worker lock and starts the next agent in the same pane, so that pane stays.
Each outcome goes to pane_end.log in the launch record folder.
Herdr upkeep runs sweep, which applies the same check to each pane with no agent (List 3003).
The sweep also closes an ended probe pane, the pane of a worker that left staff,
and a pane with no launch record whose start record or label proves a failed agent start.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import signal
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timezone
from typing import final

from scripts.accounts import moves
from scripts.agents import shutdown_record
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch, pane_starts, worker_panes
from scripts.lib import conf
from scripts.lib.probe_session import PROBE_ENV
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.whoami import quota_state


def _close_at_shell(session: str, pane: str, terminal: str, label: str | None, what: str) -> str:
    """Close a pane at its shell. A label of None accepts any pane label."""
    client = herdr.Herdr(session)
    row = client.pane_row(pane)
    if (isinstance(row, pane_reader.NoPane) or label is not None and row.get("label") != label
            or terminal and row.get("terminal_id") != terminal):
        return f"kept: the pane does not hold this {what}"
    if not isinstance(client.pane_activity(pane), herdr.PaneAtShell):
        return f"kept: the {what} pane has foreground work"
    if client.close_retained_pane(pane, terminal=str(row.get("terminal_id", ""))):
        return "closed"
    return "kept: the pane close is unproved"


def _close_consultation(session: str, pane: str, terminal: str, label: str) -> str:
    """Close a consultation pane at its shell. Its launcher may have stopped before its own close."""
    return _close_at_shell(session, pane, terminal, label, "consultation")


def close_unrecorded(session: str, pane: str, terminal: str, label: str, *, lock_seconds: float,
                     started: pane_starts.PaneStart | None = None) -> str:
    """Close a pane with no launch record when its start record or label proves a failed agent start (List 3003).

    The launcher records the pane and labels a worker pane with agent_name(owner, worker) before the agent starts.
    A failed start leaves that record or label on a pane with no launch record.
    A pane with neither stays.
    """
    if started is not None and time.time() < started.deadline:
        return "kept: the agent start is under way"
    name = started.name if started is not None else label
    record = staff.snapshot()
    owners = [row for row in record.rows if base_kind(row.kind) != "worker" and row.name
              and name.startswith(f"{row.name}-") and len(name) > len(row.name) + 1]
    if not owners:
        if started is None:
            return "kept: the pane has no launch record"
        return _close_at_shell(session, pane, terminal, None, "failed start")
    owner = max(owners, key=lambda row: len(row.name))
    worker = next((row for row in record.children(owner.id, "worker")
                   if worker_panes.agent_name(owner, row.name) == name), None)
    label_check = None if started is not None else label
    if worker is None:
        return _close_at_shell(session, pane, terminal, label_check, "failed start")
    name = staff.WorkerName.parse(worker.name)
    with worker_panes.worker_lock(owner.id, name, deadline=time.monotonic() + lock_seconds) as hold:
        if isinstance(hold, worker_panes.Kept):
            return f"kept: {hold.blocker}"
        state = worker_panes.observe_worker(owner.id, worker, staff.snapshot())
        if getattr(state, "pane", None) == pane:
            return "kept: the worker holds this pane"
        return _close_at_shell(session, pane, terminal, label_check, "failed start")


def close_ended(session: str, pane: str, terminal: str, *, lock_seconds: float) -> str:
    """Close the pane of a worker whose process ended. Return the outcome as one line."""
    entry = pane_launch.read(pane_launch.record_directory() / f"{session}.json").get(pane)
    if entry is None:
        return "kept: the pane has no launch record"
    record = staff.snapshot()
    if "staff_id" not in entry and entry.get("name"):
        return _close_consultation(session, pane, terminal, entry.get("name", ""))
    reference = entry.get("staff_id") or entry.get("session_id") or ""
    row = record.by_member_reference(reference) if reference else None
    if row is None and entry.get("environment", {}).get(PROBE_ENV):
        return _close_at_shell(session, pane, terminal, None, "probe")
    if row is None and reference:
        # The worker left staff; nothing can resume it in this pane.
        return _close_at_shell(session, pane, terminal, None, "departed worker")
    if row is None or base_kind(row.kind) != "worker":
        return "kept: the pane holds no worker"
    parent = record.parent_of(row)
    if parent is None:
        return "kept: the worker has no parent"
    name = staff.WorkerName.parse(row.name)
    deadline = time.monotonic() + lock_seconds
    with worker_panes.worker_lock(parent.id, name, deadline=deadline) as hold:
        if isinstance(hold, worker_panes.Kept):
            return f"kept: {hold.blocker}"
        claims = moves.read_member_move_claims(row.id)
        if (not isinstance(claims.pending, moves.NoPendingMemberMove)
                or not isinstance(claims.admitted, moves.NoAdmittedMemberMove)):
            return "kept: an account move owns the worker"
        if str(row.id) in shutdown_record.read():
            return "kept: a restart resumes the worker"
        current = staff.snapshot()
        state = worker_panes.observe_worker(parent.id, row, current)
        if (not isinstance(state, worker_panes.StoppedWorker) or state.pane != pane
                or terminal and state.terminal != terminal):
            return "kept: the pane does not hold this stopped worker"
        if is_test_kind(state.row.kind) and not quota_state.no_worker_mode():
            run = worker_panes.worker_run(state.row, record=current)
            if worker_panes.worker_pass(state.row, run, record=current).get("status") == "active":
                return "kept: unfinished test work stays available for an account move"
        closed = worker_panes.close(parent.id, name, lock=hold, park=worker_panes.CloseEndedPane.PROCESS_ENDED)
    if isinstance(closed, worker_panes.Closed):
        return "closed"
    return f"kept: {closed.blocker if isinstance(closed, worker_panes.Kept) else closed.reason}"


def sweep(session: str) -> list[str]:
    """Close each launched pane that has no agent and that nothing keeps. Return one line for each closed pane."""
    client = herdr.Herdr(session)
    entries = pane_launch.read(pane_launch.record_directory() / f"{session}.json")
    seconds = conf.read("shutdown").number("upkeep_row_wait_seconds")
    starts = pane_starts.read(session)
    closed: list[str] = []
    listed = client.listed("pane")
    for pane in set(starts) - {str(row.get("pane_id", "")) for row in listed}:
        pane_starts.forget(session, pane)
    for row in listed:
        pane = str(row.get("pane_id", ""))
        if row.get("agent") is not None:
            continue
        terminal = str(row.get("terminal_id", ""))
        outcome = (close_ended(session, pane, terminal, lock_seconds=seconds) if pane in entries
                   else close_unrecorded(session, pane, terminal, str(row.get("label") or ""), lock_seconds=seconds,
                                         started=starts.get(pane)))
        if outcome == "closed":
            closed.append(f"pane {pane}: closed")
    return closed


def _log(line: str) -> None:
    with (pane_launch.record_directory() / "pane_end.log").open("a", encoding="utf-8") as log:
        _ = log.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {line}\n")


@final
class Arguments(argparse.Namespace):
    session: str = ""
    pane: str = ""
    terminal: str = ""


def main(arguments: list[str] | None = None) -> int:
    # The pane can close while this runs; its hangup must not stop the close.
    _ = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--session", required=True)
    _ = parser.add_argument("--pane", required=True)
    _ = parser.add_argument("--terminal", default="")
    args = parser.parse_args(arguments, namespace=Arguments())
    try:
        outcome = close_ended(args.session, args.pane, args.terminal,
                              lock_seconds=conf.read("shutdown").number("upkeep_row_wait_seconds"))
    except (herdr_types.HerdrFailure, conf.Unusable, OSError, ValueError, subprocess.SubprocessError,
            staff.StaffRefused, staff.StaffUnreadable) as error:
        line = f"anomaly: pane {args.pane}: ended-process close failed: {' '.join(str(error).split())}"
        print(line, file=sys.stderr)
        with suppress(OSError):
            _log(line)
        return 1
    line = f"pane {args.pane}: {outcome}"
    print(line)
    with suppress(OSError):
        _log(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
