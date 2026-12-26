"""The finished result of a detached run and its worker pass."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from importlib import import_module
import math
from pathlib import Path
import time
from typing import TYPE_CHECKING, Literal, cast

from scripts.agents.detached_run_record import RunRecord as CommandRunRecord, read_detached_record_if_present
from scripts.agents.worker_lifecycle import DETACHED_RUNS_DIR
from scripts.production import staff

if TYPE_CHECKING:
    from scripts.herdr import worker_panes


class ResultPassOwnership(Enum):
    CURRENT = "the result belongs to the current pass"
    OTHER_PASS = "the result belongs to another pass or run folder"
    OUTSIDE_PASS = "the result does not belong to a pass"
    UNKNOWN = "the result's pass ownership is unknown"


def result_pass_ownership(record: CommandRunRecord, worker: staff.StaffRow, run: Path,
                          passed: dict[str, object]) -> ResultPassOwnership:
    """Use the same ownership decision for submission and restore."""
    if record["staff_id"] != worker.id:
        return ResultPassOwnership.OTHER_PASS
    instance = passed.get("instance_id")
    linked = record.get("pane_dispatch_id")
    if Path(record["session_dir"]).resolve() != run.resolve():
        from scripts.direct import progress_history
        from scripts.herdr import worker_panes

        current = progress_history.recorded_dispatch_run(worker.id)
        if (not isinstance(linked, str) or not linked or linked != instance
                or not isinstance(current, progress_history.RecordedDispatchRun)
                or current.directory.resolve() != run.resolve()
                or worker_panes.worker_pass(worker, run).get("instance_id") != linked):
            return ResultPassOwnership.OTHER_PASS
    if isinstance(linked, str):
        if linked == "":
            return ResultPassOwnership.OUTSIDE_PASS
        if isinstance(instance, str) and instance:
            return ResultPassOwnership.CURRENT if linked == instance else ResultPassOwnership.OTHER_PASS
        return ResultPassOwnership.UNKNOWN
    if "pane_dispatch_id" in record:
        return ResultPassOwnership.UNKNOWN
    active = passed.get("status") in ("active", "refused")
    if not instance and not active:
        return ResultPassOwnership.OUTSIDE_PASS
    started = passed.get("started_at")
    if (isinstance(instance, str) and instance and active
            and isinstance(started, (int, float)) and not isinstance(started, bool)
            and 0 <= started <= record["started_at"] < math.inf):
        return ResultPassOwnership.CURRENT
    return ResultPassOwnership.UNKNOWN


def matching_finished_result(worker: staff.StaffRow, run: Path, passed: dict[str, object],
                             run_id: str) -> CommandRunRecord | None:
    """Check the saved result against the worker and its current pass under the worker lock."""
    if not run_id or Path(run_id).name != run_id:
        return None
    try:
        record = read_detached_record_if_present(run / DETACHED_RUNS_DIR / (run_id + ".json"))
    except SystemExit:
        return None
    if (record is None or record["status"] != "finished" or not record.get("pane_dispatch_id")
            or record.get("pane_dispatch_id") != passed.get("instance_id")
            or result_pass_ownership(record, worker, run, passed) is not ResultPassOwnership.CURRENT):
        return None
    return record


@dataclass(frozen=True)
class ResultSubmissionPass:
    """The assignment and stage checked before input."""

    instance: str
    completion: str

    def __post_init__(self) -> None:
        if not self.instance or not self.completion:
            raise ValueError("result receipt requires a pass and completion id")


class UnknownResultStage(Enum):
    UNKNOWN = "the worker stage is unknown"


class ResultWithoutPass(Enum):
    OUTSIDE = "the result was submitted outside a pass"


def result_submission_pass(passed: dict[str, object]) -> ResultSubmissionPass | ResultWithoutPass | UnknownResultStage:
    from scripts.direct import pass_record

    instance = passed.get("instance_id")
    if not isinstance(instance, str) or not instance:
        return ResultWithoutPass.OUTSIDE
    completion = pass_record.dispatch_delivery(passed).completion_id
    return ResultSubmissionPass(instance, completion) if completion else UnknownResultStage.UNKNOWN


def resume_result_worker(member: staff.StaffRow, hold: worker_panes.WorkerLockHold, run: Path,
                         stage: ResultSubmissionPass) -> str:
    """Resume the verified pass under the worker lock. Return the failure reason or an empty string."""
    from scripts.herdr import worker_panes

    worker = import_module("scripts.production.worker")
    restore = cast(Callable[[staff.StaffRow, staff.StaffId, worker_panes.WorkerLockHold], Literal[True] | str],
                   worker.restore_parked_worker)
    clear = cast(Callable[[staff.StaffRow, worker_panes.ParkWaitingPass], bool], worker.clear_result_park)
    restored = restore(member, hold.parent, hold)
    if isinstance(restored, str):
        return restored
    if not clear(member, worker_panes.ParkWaitingPass(run, stage.instance, stage.completion)):
        return "the parked pass changed"
    return ""


def retry_pane_change(reason: str, start: float) -> bool:
    """Give a changing pane two seconds to settle. The caller must release the worker lock first."""
    from scripts.herdr import worker_panes

    remaining = start + 2.0 - time.monotonic()
    if remaining <= 0 or not isinstance(reason, worker_panes.PaneTransition):
        return False
    time.sleep(min(0.2, remaining))
    return True


def resume_details(record: CommandRunRecord) -> str:
    code = record.get("exit_code")
    status = f"exit {code}" if isinstance(code, int) else "no exit status"
    return f"{status}\nLog: {record['log']}"
