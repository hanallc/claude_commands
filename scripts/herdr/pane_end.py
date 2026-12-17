"""Close a worker or consultation pane when its agent process ends (List 2966).

The pane shell starts this in the background after the agent command returns.
An account move or a restart holds the worker lock and starts the next agent in the same pane, so that pane stays.
Each outcome goes to pane_end.log in the launch record folder.
Herdr upkeep runs sweep, which applies the same check to each pane with no agent (List 3003).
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
from scripts.herdr import pane_reader, herdr, herdr_types, pane_launch, worker_panes
from scripts.lib import conf
from scripts.production import staff
from scripts.production.development_roles import base_kind, is_test_kind
from scripts.whoami import quota_state


def _close_consultation(session: str, pane: str, terminal: str, label: str) -> str:
    """Close a consultation pane at its shell. Its launcher may have stopped before its own close."""
    client = herdr.Herdr(session)
    row = client.pane_row(pane)
    if isinstance(row, pane_reader.NoPane) or row.get("label") != label or terminal and row.get("terminal_id") != terminal:
        return "kept: the pane does not hold this consultation"
    if not isinstance(client.pane_activity(pane), herdr.PaneAtShell):
        return "kept: the consultation pane has foreground work"
    if client.close_retained_pane(pane, terminal=str(row.get("terminal_id", ""))):
        return "closed"
    return "kept: the pane close is unproved"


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
    closed: list[str] = []
    for row in client.listed("pane"):
        pane = str(row.get("pane_id", ""))
        if row.get("agent") is not None or pane not in entries:
            continue
        if close_ended(session, pane, str(row.get("terminal_id", "")), lock_seconds=seconds) == "closed":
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
                              lock_seconds=conf.read("shutdown").number("pane_end_lock_wait_seconds"))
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
