"""Submit a restored assignment through the private test transport."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]


def submit_recovery_fixture(command: list[str], env: dict[str, str], *, capture: bool = False,
                            check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run the restored turn against a private pane and transport."""
    from scripts.direct import pass_record, progress_history
    from scripts.herdr import herdr, pane_reader, worker_panes
    from scripts.production import staff, worker

    if Path(command[1]).resolve() != ROOT / "scripts/production/worker.py":
        raise AssertionError(f"unexpected launcher command {command}")
    run = Path(command[command.index("--session-dir") + 1])
    instance = command[command.index("--new-pass-instance-id") + 1]
    completion = command[command.index("--dispatch-id") + 1]
    with patch.dict(os.environ, env, clear=True):
        restored = progress_history.restored_assignment(run, instance, completion)
        assert isinstance(restored, progress_history.RestoredAssignment), restored
        record = staff.authority_snapshot()
        row = record.by_id(restored.key.staff_id)
        assert row is not None
        owner = record.parent_of(row)
        assert owner is not None
        pane = worker_panes.OpenWorker(row, "fixture-pane", "fixture-terminal", herdr.AgentStatus.IDLE)
        delivery = pass_record.dispatch_delivery(restored.record)
        with (patch.object(worker, "_dispatch_ready", return_value=pane),
              patch.object(worker, "_compact_before_dispatch"),
              patch.object(herdr, "check_target", return_value=True),
              patch.object(pane_reader, "herdr_binary", return_value=env["FIXTURE_HERDR"])):
            result = worker.dispatch_turn(owner.id, pane, herdr.Herdr("fixture"), delivery.line,
                                          completion, run=run, instance_id=instance,
                                          before_input=lambda _row: worker_panes.CloseAllowed())
        if result is worker.DispatchSubmission.SUBMITTED:
            progress_history.confirm_assignment_submission(run, instance, completion)
    completed = subprocess.CompletedProcess(command, result, "submitted\n" if capture else "", "")
    if check:
        completed.check_returncode()
    return completed
