"""Run each program of one gate controller process with a fake AWS that keeps its state in files.

test_gate_wait starts this module as the controller. The controller replaces itself with the wait program,
and the wait program with the resumed controller. This module takes the place of both, so each one runs
its real main() and only the AWS transport, the alerts and the launch watch are fixtures.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from functools import partial
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from typing import Literal, cast, override
from unittest import mock

from scripts.aws_target import cloud_gate, gate_fork_server, gate_wait, launch_watch, s3_presign
from scripts.aws_target.aws_cli import AwsCli
from scripts.aws_target.cloud_gate_test_support import FakeGateAws, FixtureArtifacts
from scripts.build_queue import snapshot_codec

MODULE = 'scripts.aws_target.gate_wait_test_support'
FOLDER_ENV = 'GATE_WAIT_FIXTURE'
Part = Literal['start', 'wait', 'end', 'cleanup']
Point = Literal['', 'start', 'start exec', 'wait', 'wait exec', 'end']


@dataclass(frozen=True)
class Plan:
    """The box that the fake AWS shows, and what the fixture does at one point of the run."""
    log: str = 'fixture cloud output\n'
    result: str = ''
    result_at: Point = ''
    state: str = 'running'
    s3_error: str = ''
    stop_at: Point = ''
    damage_record_at: Point = ''
    refuse_exec_at: Point = ''


@dataclass(frozen=True)
class Call:
    part: Part
    pid: int
    operation: str


def write_plan(folder: Path, plan: Plan) -> None:
    replacement = folder / 'plan.new'
    _ = replacement.write_text(json.dumps(snapshot_codec.snapshot_value(plan)))
    _ = replacement.replace(folder / 'plan.json')


def read_plan(folder: Path) -> Plan:
    return cast(Plan, snapshot_codec.parse_snapshot_value(cast(object, json.loads((folder / 'plan.json').read_text())), Plan))


def read_calls(folder: Path) -> list[Call]:
    path = folder / 'calls.jsonl'
    lines = path.read_text().splitlines() if path.exists() else []
    return [cast(Call, snapshot_codec.parse_snapshot_value(cast(object, json.loads(line)), Call)) for line in lines]


class FileGateAws(FakeGateAws):
    """Read the box from the plan file, so the programs of one process see one box."""

    def __init__(self, folder: Path, part: Part) -> None:
        super().__init__()
        self.folder: Path = folder
        self.part: Part = part

    @override
    def __call__(self, arguments: Sequence[str], **options: object) -> subprocess.CompletedProcess[str]:
        plan = read_plan(self.folder)
        self.log: str = plan.log
        self.state: str = plan.state
        self.has_result: bool = bool(plan.result) and (not plan.result_at or (self.folder / plan.result_at).exists())
        if self.has_result:
            self.result: dict[str, object] = cast(dict[str, object], json.loads(plan.result))
        if (self.folder / 'terminated').exists():
            self.terminated_instances.add('i-fixture')
        operation = arguments[list(arguments).index('--region') + 3]
        with (self.folder / 'calls.jsonl').open('a') as stream:
            _ = stream.write(json.dumps(snapshot_codec.snapshot_value(Call(self.part, os.getpid(), operation))) + '\n')
        if operation == 'list-objects-v2':
            if plan.stop_at == self.part:
                signal.raise_signal(signal.SIGTERM)
            if plan.s3_error and self.part == 'wait':
                return subprocess.CompletedProcess(list(arguments), 1, '', plan.s3_error)
        reply = super().__call__(arguments, **options)
        if self.terminated:
            (self.folder / 'terminated').touch()
        return reply


def main() -> int:
    folder = Path(os.environ[FOLDER_ENV])
    argument = sys.argv[1]
    parts: dict[str, Part] = {gate_wait.RESUME: 'end', '--worker': 'start', '--cleanup': 'cleanup'}
    part = parts.get(argument, 'wait')
    # A stop that arrived during the exec waits in the process. It ends this program here.
    _ = signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM})
    fake = FileGateAws(folder, part)
    execute = os.execv

    def execv(program: str, arguments: list[str]) -> None:
        plan = read_plan(folder)
        point = part + ' exec'
        (folder / point).touch()
        if plan.refuse_exec_at == point:
            raise OSError('fixture exec refusal')
        if plan.damage_record_at == point:
            _ = (folder / 'attempt' / gate_wait.RECORD_FILE).write_text('{')
        if plan.stop_at == point:
            _ = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
            signal.raise_signal(signal.SIGTERM)
        execute(program, arguments)

    with (mock.patch.object(gate_wait, 'WAIT_MODULE', MODULE), mock.patch.object(gate_wait, 'CONTROLLER_MODULE', MODULE),
          mock.patch.object(s3_presign, 'Reader', FixtureArtifacts),
          mock.patch.object(gate_wait, 'AwsCli', partial(AwsCli, execute=fake)),
          mock.patch.object(cloud_gate, 'AwsCli', partial(AwsCli, execute=fake)),
          mock.patch.object(os, 'execv', execv),
          mock.patch.object(launch_watch, 'start'), mock.patch.object(cloud_gate, 'alert_gate_fault')):
        if part == 'wait':
            return gate_wait.main()
        if part == 'end':
            return gate_fork_server.main()
        if part == 'cleanup':
            return cloud_gate.main()
        status = int(sys.argv.pop())
        return gate_fork_server.run_controller(gate_wait.Handoff(status, tuple(sys.argv[1:])))


if __name__ == '__main__':
    sys.exit(main())
