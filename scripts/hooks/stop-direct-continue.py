#!/usr/bin/env python3
"""Wake an active unit run after its turn ends near compaction.

The separate asyncRewake Stop entry runs this hook in the background.
Exit 2 sends the reason from stderr to the agent in a system-reminder.
The guards permit declared waits and stops without context measurements.
A pending CLI background task permits a stop for every director.
The hook wakes above the threshold only when the final line differs from the last wake.
A unit stops without a wake when its work records show no work.
For a direct unit, also check the open phases, the plan, and the work queue.
An open phase is work only when no open wait names it and it had an event in the last work_folder.keep_days days.
Own detached runs supply later notices and do not count as merge work.
Unknown work state permits the stop and reports one anomaly line.
A director can stop while only its own detached runs remain live.
Paused status lines permit the stop without a wake.
Exceptions permit the stop without output.
"""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from scripts.production.development_roles import base_kind
from scripts.hooks.context_usage import (
    HookInput,
    auto_compact_window,
    handoff_threshold,
    measure,
    pending_background_tasks,
    trigger_tokens,
)
from scripts.direct.turn_wait import NoTurnWait, declared_turn_wait, turn_wait_reason
from scripts.hooks.direct_run import active_run
from scripts.hooks.conversation_pause import DirectorTurn, director_turn
from scripts.lib.atomic_file import write_text_atomic
from scripts.lib.unit_runs import report_anomaly
from scripts.message import review_hold
from scripts.production import staff
from scripts.production.stall_watch_config import watch_config

REASON = """\
{command} run active, {tokens:,} / {trigger:,} tokens ({percent}%).
Compaction runs when the context reaches {trigger:,} tokens. It does not run while the session is idle.
Take the next workflow action now. Do not wait for compaction.
After compaction, read ~/.claude/commands/{command_file}.md in full.
Then read each stub file whose moment is live.
If you need a user decision, state it in one line and end the turn."""


class StopPayload(HookInput, total=False):
    last_assistant_message: str


def build_reason(tokens: int, trigger: int, command: str) -> str:
    percent = round(100 * tokens / trigger) if trigger else 100
    return REASON.format(tokens=tokens, trigger=trigger, percent=percent, command=command,
                         command_file=command.removeprefix("/").replace(":", "/"))


@dataclass(frozen=True)
class UnitWorkFound:
    evidence: str


@dataclass(frozen=True)
class UnitIdle:
    pass


@dataclass(frozen=True)
class UnitWorkUnknown:
    errors: tuple[str, ...]


type UnitWorkState = UnitWorkFound | UnitIdle | UnitWorkUnknown


def direct_work_state(session_dir: Path, row: staff.StaffRow) -> UnitWorkState:
    """Check the work queue and the records of the run."""
    from scripts.direct import pass_record, plan_history, progress_history, recorder_state
    from scripts.lint import ended_work
    from scripts.production import unit_queue, unit_queue_map

    errors: list[str] = []
    moved = unit_queue_map.moved(row.id)
    if moved:
        try:
            from scripts.production import owner_work
            from scripts.production.list_records import WorkStep
            from scripts.production.work_read import WorkAction
            for work in owner_work.read(row.id):
                if (work.action not in (WorkAction.NOTHING, WorkAction.TAKE_STYLE_TICKETS)
                        and work.step not in (WorkStep.MERGING, WorkStep.PROVING)):
                    return UnitWorkFound(f"{work.item.id} {owner_work.action_text(work)}")
        except Exception as error:
            errors.append("List work: " + " ".join(str(error).splitlines()))
    else:
        queue = unit_queue.state_path(row.id)
        try:
            if unit_queue.read_items(row.id):
                return UnitWorkFound(f"{queue}: queued work")
        except (OSError, ValueError) as error:
            errors.append(f"{queue}: {error}")

    path = session_dir / recorder_state.STATE_FILENAME
    try:
        state = recorder_state.read_state(path)
        if not state.get("working_dir"):
            pass_record.staff_paths(state, row)
        if progress_history.phases_at_work(state, time.time() - ended_work.keep_seconds()):
            return UnitWorkFound(f"{path}: open phase")
        raw_passes = state.get("pass", {})
        if pass_record.open_passes(state):
            return UnitWorkFound(f"{path}: active dispatch")
        if not isinstance(raw_passes, dict):
            errors.append(f"{path}: invalid dispatch records")
        raw_phases = state.get(recorder_state.OPEN_PHASES_KEY)
        if not isinstance(raw_phases, list):
            errors.append(f"{path}: invalid open phases")
        plan = state.get("project_plan_doc") or state.get("plan_doc")
        if not moved and isinstance(plan, str) and plan:
            working_dir = Path(pass_record.string(state.get("working_dir")))
            if not working_dir.is_absolute() and not Path(plan).expanduser().is_absolute():
                raise ValueError("The plan has no recorded worktree.")
            plan_path = plan_history.resolve_plan_path(working_dir, plan)
            if plan_path.is_file() and any(not phase["done"] for phase in plan_history.plan_phases(plan_path)):
                return UnitWorkFound(f"{plan_path}: pending phase")
    except (OSError, ValueError, recorder_state.OldRecorderState) as error:
        errors.append(f"{path}: {error}")

    return UnitWorkUnknown(tuple(errors)) if errors else UnitIdle()


def unit_work_state(session_dir: Path, row: staff.StaffRow) -> UnitWorkState:
    """Check the work that can require a direct or merge unit to wake."""
    from scripts.agents.detached_runs import DETACHED_RUNS_DIR, live_run_evidence_for_staff
    from scripts.direct.progress_history import ActiveDispatch, ActiveDispatchUnavailable, active_dispatch
    from scripts.message import send

    errors: list[str] = []
    if staff.unit_command(row) == "/unit:direct":
        direct = direct_work_state(session_dir, row)
        if isinstance(direct, UnitWorkFound):
            return direct
        if isinstance(direct, UnitWorkUnknown):
            errors.extend(direct.errors)

    workers: list[staff.StaffRow] = []
    try:
        workers = staff.local_snapshot().children(row.id, "worker")
    except (OSError, ValueError) as error:
        errors.append(f"staff: {error}")
    for worker in workers:
        dispatch = active_dispatch(worker.id, session_dir)
        if isinstance(dispatch, ActiveDispatch):
            return UnitWorkFound(f"{worker.id}: active dispatch {dispatch.instance_id}")
        if isinstance(dispatch, ActiveDispatchUnavailable):
            errors.append(dispatch.reason)
    identities = frozenset(worker.id for worker in workers)
    runs = session_dir / DETACHED_RUNS_DIR
    try:
        evidence = live_run_evidence_for_staff(runs, identities)
        if evidence.runs:
            evidence.report_errors()
            return UnitWorkFound(f"{runs}: live detached run")
        errors.extend(str(error) for error in evidence.read_errors)
    except (OSError, ValueError) as error:
        errors.append(f"{runs}: {error}")

    # Read queued messages without consuming them, including older queue paths.
    keys = {send.staff_queue_key(row.id), f"session-{row.current_session}",
            f"session:{row.current_session}", f"codex:{row.current_session}", str(row.current_session)}
    own_paths = {send.queue_path(key) for key in keys}
    paths = set(own_paths)
    queue = send.STATE / "queue"
    try:
        paths.update(path for path in queue.iterdir() if path.name.endswith(".jsonl"))
    except FileNotFoundError:
        pass
    except OSError as error:
        errors.append(f"{queue}: {error}")
    for path in sorted(paths):
        try:
            messages = send.read_queue(path)
        except (OSError, ValueError) as error:
            errors.append(f"{path}: {error}")
            continue
        for message in messages:
            owner = message.get("stable_recipient", "")
            if owner in keys or path in own_paths and not owner.startswith("staff:"):
                return UnitWorkFound(f"{path}: queued message")
    return UnitWorkUnknown(tuple(errors)) if errors else UnitIdle()


def work_allows_stop(session_dir: Path, row: staff.StaffRow) -> bool:
    errors: list[str] = []
    if staff.unit_command(row) == "/unit:direct":
        from scripts.agents.detached_runs import DETACHED_RUNS_DIR, live_run_evidence_for_staff

        runs = session_dir / DETACHED_RUNS_DIR
        try:
            evidence = live_run_evidence_for_staff(runs, frozenset({row.id}))
            if evidence.runs:
                return True
            errors.extend(str(error) for error in evidence.read_errors)
        except (OSError, ValueError) as error:
            errors.append(f"{runs}: {error}")
    work = unit_work_state(session_dir, row)
    if isinstance(work, UnitWorkFound):
        return False
    if isinstance(work, UnitWorkUnknown):
        errors.extend(work.errors)
    if errors:
        reason = " ".join("; ".join(dict.fromkeys(errors)).splitlines())
        report_anomaly(f"anomaly: stop-direct-continue: {reason}")
    return True


def main() -> None:
    payload = cast(StopPayload, json.loads(sys.stdin.read()))

    # Subagents return results instead of directing unit runs.
    if payload.get("agent_id"):
        return

    session_id = payload.get("session_id")
    if not session_id:
        return
    if director_turn(session_id) is DirectorTurn.HOLD:
        return
    review_hold.wake_kept_at_turn_end("session:" + session_id)
    session_dir = active_run(session_id)
    if session_dir is None:
        return
    row = staff.local_by_current_session(session_id)
    command = staff.unit_command(row if row is not None and base_kind(row.kind) == "unit" else "direct")
    # A declared wait is a real stop, including a restated decision after a
    # compaction block. Record before the compaction and background-work guards.
    final_message = payload.get("last_assistant_message", "")
    if not isinstance(declared_turn_wait(final_message), NoTurnWait):
        # The recorder imports cost more than the rest of the hook; a line without a wait needs none of them.
        from scripts.direct.progress_history import record_turn_wait

        if record_turn_wait(session_dir, session_id, final_message):
            return
    # Measure first: the window is clamped to the model's own context window, and
    # only the transcript names the model or, for Codex, the window.
    measurement = measure(payload)
    if measurement is None:
        return
    window = auto_compact_window(measurement["model"], recorded=measurement["window"])
    if window is None:
        return
    tokens = measurement["tokens"]
    if tokens < handoff_threshold(window):
        return
    if pending_background_tasks(payload):
        return
    if command == "/unit:merge" and row is not None and work_allows_stop(session_dir, row):
        return

    status = turn_wait_reason(final_message)
    if re.search(
        watch_config(status_defaults=True)["paused_status_pattern"].strip(), status, re.IGNORECASE
    ):
        return

    if command != "/unit:merge" and row is not None:
        if command == "/unit:direct" and base_kind(row.kind) == "unit":
            if work_allows_stop(session_dir, row):
                return
        else:
            from scripts.agents.detached_runs import DETACHED_RUNS_DIR, live_runs_for_staff

            if live_runs_for_staff(session_dir / DETACHED_RUNS_DIR, frozenset({row.id})):
                return

    wake_line = session_dir / "compaction_wake_line"
    try:
        if wake_line.read_text(encoding="utf-8") == status:
            return
    except FileNotFoundError:
        pass
    write_text_atomic(wake_line, status)

    print(build_reason(tokens, trigger_tokens(window), command), file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A hook must never wedge the turn it guards.
        pass
    sys.exit(0)
