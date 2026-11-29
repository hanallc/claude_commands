"""Run the detached compaction helper in a child process with private pane, notice and process fakes.

The child imports only what the helper needs, so each start costs less than a test_worker import.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast, override
from unittest.mock import patch

from scripts.agents import detached_run_process, detached_runs
from scripts.direct import progress_history
from scripts.herdr import herdr, worker_panes
from scripts.message import send
from scripts.production import staff, worker, worker_admission

SUPERVISOR_RECORDS = detached_run_process.supervisor_records


def skip_fsync(_descriptor: int) -> None:
    """Fixture files are removed after the test, so they need no disk durability."""


def own_processes(root: int | None = None) -> list[Path]:
    """List the test process (this one by default) and its descendants: the only supervisors a fixture starts."""
    pending, found = [os.getpid() if root is None else root], list[Path]()
    while pending:
        process = Path(f"/proc/{pending.pop()}")
        found.append(process)
        for children in process.glob("task/*/children"):
            try:
                pending.extend(int(pid) for pid in children.read_text().split())
            except OSError:
                continue
    return found


@contextmanager
def empty_run_slices() -> Generator[None]:
    """Read run slice units from an empty folder: the machine slice can hold thousands of real units."""
    with (TemporaryDirectory() as folder,
          patch.object(detached_runs, "_user_run_slice_directory", return_value=Path(folder))):
        yield


def run_compaction_helper_fixture() -> int:
    """Run the helper CLI with a private pane transport and notice sink."""
    case, worker_pane, worker_terminal, transcript, notices, done, *arguments = sys.argv[1:]
    source = Path(transcript)
    run_process = cast(Callable[..., subprocess.CompletedProcess[str]], subprocess.run)

    class HelperPane(herdr.Herdr):
        @override
        def composer(self, pane: str) -> herdr.NoComposer:
            assert pane == worker_pane
            return herdr.NoComposer()

        @override
        def wait_turn_end(self, pane: str, timeout_ms: int) -> herdr.WaitTimedOut:
            assert pane == worker_pane and timeout_ms >= 0
            return herdr.WaitTimedOut()

    def observe(parent: staff.StaffId, row: staff.StaffRow, record: staff.StaffSnapshot) -> worker_panes.OpenWorker:
        assert row.reports_to(parent) and record.by_id(row.id) == row
        return worker_panes.OpenWorker(row, worker_pane, worker_terminal, herdr.AgentStatus.IDLE)

    def close_pane(parent: staff.StaffId, name: staff.WorkerName, *,
                   lock: worker_panes.WorkerLockHold) -> worker_panes.Closed:
        row = worker_admission.find_worker(staff.snapshot(), parent, name.value)
        assert row is not None and lock.owns(row)
        return worker_panes.Closed()

    def check_target(target: str, *, action: str, place: herdr.HerdrPlace, terminal: str,
                     **options: object) -> bool:
        del options
        row = staff.snapshot().by_current_session(target)
        return (row is not None and row.kind == "worker" and action == "keys"
                and place.pane == worker_pane and terminal == worker_terminal)

    def record_prompt(line: str) -> None:
        with source.open("a") as stream:
            _ = stream.write(json.dumps({"type": "event_msg", "payload": {
                "type": "user_message", "message": line}}) + "\n")

    def pane_transport(command: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        if command[0] != os.environ["HERDR_BIN"]:
            return run_process(command, **options)
        assert case != "receipt with failed confirmation", command
        assert command[3:6] == ["agent", "prompt", worker_pane], command
        line = command[6]
        if line == "/compact":
            if case == "failure before input":
                raise OSError("fixture compaction failed")
            with source.open("a") as stream:
                _ = stream.write('{"type":"compacted"}\n')
            return subprocess.CompletedProcess(command, 0, "{}", "")
        record_prompt(line)
        raise OSError("fixture lost the prompt response")

    def refuse_confirmation(run: Path, instance_id: str, completion_id: str, *, worker_thread: str) -> None:
        assert run == Path(arguments[arguments.index("--session-dir") + 1])
        assert instance_id == arguments[arguments.index("--dispatch-id") + 1]
        assert completion_id == arguments[arguments.index("--completion-id") + 1]
        assert worker_thread
        raise OSError("fixture could not save confirmation")

    def notify(options: send.Options, *, membership: staff.StaffSnapshot) -> send.Result:
        assert membership.rows
        with Path(notices).open("a") as stream:
            _ = stream.write(json.dumps(send.body_text(options)) + "\n")
        return send.Result("sent", "private director")

    test_process = os.getppid()
    with (ExitStack() as faults, patch.object(worker_panes, "observe_worker", new=observe),
          patch.object(detached_run_process, "supervisor_records",
                       new=lambda: SUPERVISOR_RECORDS(own_processes(test_process))),
          empty_run_slices(), patch.object(os, "fsync", new=skip_fsync),
          patch.object(worker_panes, "close", new=close_pane),
          patch.object(herdr, "check_target", new=check_target),
          patch.object(herdr, "Herdr", new=HelperPane),
          patch.object(subprocess, "run", new=pane_transport),
          patch.object(send, "_send", new=notify)):
        if case == "receipt with failed confirmation":
            run = Path(arguments[arguments.index("--session-dir") + 1])
            record = staff.snapshot()
            row = record.by_id(staff.StaffId(arguments[arguments.index("--worker-id") + 1]))
            assert row is not None
            delivery = progress_history.dispatch_delivery(worker_panes.worker_pass(row, run, record=record))
            assert delivery.line
            record_prompt(delivery.line)
            _ = faults.enter_context(patch.object(progress_history, "confirm_assignment_submission", new=refuse_confirmation))
        code = worker.main(arguments)
    with Path(done).open("w") as stream:
        _ = stream.write(f"{int(code)}\n")
    return code
