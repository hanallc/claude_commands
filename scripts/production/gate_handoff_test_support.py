"""The gate child of the direct placement tests in test_gate.py.

The handoff child imports this module by name. It keeps the imports small,
because each child start pays for them.
"""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from unittest import mock

from scripts.build_hold import build_hold
from scripts.build_queue import admission_client, admission_wire, placement
from scripts.lib.build_steps import GATE_PRELAUNCH_REFUSED_STATUS, gate_job_for_command
from scripts.production import gate


GATE_EVENTS = ".git/gate-events"


def record_gate_event(source: Path, event: str) -> None:
    with (source / GATE_EVENTS).open("a") as log:
        _ = log.write(f"{event}\n")


def run_affected_gate_fixture(status: int | None, detail: str, *, folder_cleanup_error: str) -> int:
    """Run the gate in the child that receives the handoff."""
    source = Path.cwd()
    path = source / ".git" / "assignment.json"
    assert os.environ["BUILDLOG_PLACEMENT_FILE"] == str(path)
    assignment = admission_wire.read_assignment(path).assignment
    identity = build_hold.ProcessIdentity(assignment.owner.pid, assignment.owner.start_time)
    reply = admission_wire.PlacementStatusReply(admission_wire.KnownPlacementStatus(
        assignment, placement.CurrentAssignment(), placement.NoProviderClaim()))

    @contextmanager
    def run_folder(_parent: Path) -> Generator[Path]:
        try:
            yield source
        finally:
            if folder_cleanup_error:
                raise PermissionError(folder_cleanup_error)

    def run(args: gate.GateArguments, mode: gate.SuiteMode, target: gate.GateTarget) -> int:
        record_gate_event(source, "guest")
        assert args.prepared_copy
        assert mode is gate.SuiteMode.TARGETED
        if status is None:
            return 0
        assert target == gate.MacLinuxAssignment(assignment)
        if status == GATE_PRELAUNCH_REFUSED_STATUS:
            raise gate.MacLinuxTookNoRun(detail)
        raise gate.GateSettlementPending(detail)

    with (mock.patch.object(build_hold, "caller_processes", return_value=frozenset({identity})),
          mock.patch.object(gate, "gate_job_from_process",
                            return_value=gate_job_for_command(("gate.py", *sys.argv[1:]))),
          mock.patch.object(admission_client, "placement_status", return_value=reply),
          mock.patch.object(gate, "test_run_folder", side_effect=run_folder),
          mock.patch.object(gate, "run_tests_only", side_effect=run) as suite):
        code = gate.main()
    if status is None:
        suite.assert_not_called()
    else:
        suite.assert_called_once()
    record_gate_event(source, "child finished")
    return code
