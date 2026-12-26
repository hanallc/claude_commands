"""Publish a build queue view for tests that remove build folders."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time

from scripts.build_queue import admission_protocol, admission_records, queue_snapshot
from scripts.lint import memory_admit
from scripts.lint.memory_test_support import admission_policy_fixture

FRESH_SECONDS = 86_400


def publish_queue_view(build_log: Path, *, waiting: tuple[admission_records.WaitingStep, ...] = (),
                       running: tuple[admission_records.RunningStep, ...] = ()) -> None:
    """Write the view file of a queue with these steps below the build log root. The default queue is empty."""
    now = time.time()
    inputs = admission_records.QueueInputs(
        [], (), (), admission_records.HostMemory(30 * admission_records.GIB, 60 * admission_records.GIB),
        admission_records.NO_PRESSURE_HOLD, admission_records.ReadyToStart(), now)
    reading = memory_admit.queue_read_from(inputs, admission_policy_fixture())
    reading = replace(reading, view=replace(reading.view, waiting=waiting, running=running))
    directory = build_log / "admission"
    directory.mkdir(parents=True, exist_ok=True)
    reply = admission_protocol.encode_reply(admission_protocol.ViewReply(reading)).encode()
    queue_snapshot.write_view_snapshot(directory, now, now + FRESH_SECONDS, reply)
