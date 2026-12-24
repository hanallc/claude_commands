"""Wait for an AWS gate box in a small program that keeps the process of its controller.

The controller starts the box, saves a WaitRecord and replaces its program with this one. The process
keeps its pid, its start time and its locks, so the run has one owner at each moment. This program reads
the box log for the Builds page. When the controller must act, it replaces itself with the controller
program, which reads the record and ends the run. Import no ledger or gate controller code here.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import traceback
from typing import cast

from scripts.aws_target import s3_presign
from scripts.aws_target.aws_cli import AwsCli, AwsUnavailable, GateAwsCliCall
from scripts.aws_target.box_log import BoxPage
from scripts.build_queue import snapshot_codec
from scripts.lib import conf, file_lock
from scripts.lib.atomic_file import write_text_atomic

RECORD_FILE = 'gate-wait.json'
WAIT_MODULE = 'scripts.aws_target.gate_wait'
CONTROLLER_MODULE = 'scripts.aws_target.gate_fork_server'
RESUME = '--resume'


@dataclass
class PollOutage:
    started_at: float | None = None

    def reset(self) -> None:
        self.started_at = None

    def retry_after_failure(self, error: AwsUnavailable, now: float) -> bool:
        if not s3_presign.aws_down(str(error)):
            return False
        if self.started_at is None:
            self.started_at = now
        if now - self.started_at >= conf.read_or_repository('cloud_gate').number('observe_outage_s'):
            return False
        print(f'Cloud gate poll skipped: {error}', flush=True)
        return True


@dataclass(kw_only=True)
class BoxWatch:
    """The box, and what the controller has seen of it. The deadlines use the monotonic clock of the machine."""
    instance: str
    region: str
    zone: str
    bucket: str
    unreachable_wait_s: float
    next_instance_check: float
    last_answer: float
    test_deadline: float | None = None
    result_deadline: float | None = None
    ec2_outage: PollOutage = field(default_factory=PollOutage)
    s3_outage: PollOutage = field(default_factory=PollOutage)
    seen_log_etag: str = ''
    downloaded_log_etag: str = ''

    def saw_log(self, etag: str, now: float) -> None:
        """A changed log is an answer of the box."""
        if etag != self.seen_log_etag:
            self.seen_log_etag = etag
            self.last_answer = now

    def silent_s(self, now: float) -> float:
        """Return how long the box sent no log. After the test deadline, the result deadline applies instead."""
        return now - self.last_answer if self.test_deadline is None or now < self.test_deadline else 0.0

    def start_tests(self, now: float, limit_s: float, margin_s: float) -> None:
        """Start the test time limit at the first runner line."""
        self.test_deadline = now + limit_s
        # The guest needs time to stop its tests and upload the final log and result.
        self.result_deadline = self.test_deadline + margin_s
        self.next_instance_check = min(self.next_instance_check, self.test_deadline)


@dataclass(frozen=True)
class LoopInProcess:
    """This controller keeps the wait in its own program."""


@dataclass(frozen=True)
class Handoff:
    """The status descriptor and the arguments that each program of one controller process passes on."""
    status: int
    arguments: tuple[str, ...]
    resumed: bool = False


LOOP_IN_PROCESS = LoopInProcess()


@dataclass(frozen=True)
class WaitRecord:
    """The facts that the wait program and the resumed controller need. It holds no credentials."""
    pid: int
    start: str
    attempt: str
    expires: float
    limit_s: float
    profile: str
    api_region: str
    api_timeout_s: float
    watch: BoxWatch
    page: BoxPage
    calls: tuple[GateAwsCliCall, ...]
    # The epoch second at which AWS last named the box as running; 0 when only the first controller saw it.
    running_seen_at: int
    # The controller writes and reads these facts itself, so the wait program keeps them as text.
    controller: str


def save_record(folder: Path, record: WaitRecord) -> None:
    write_text_atomic(folder / RECORD_FILE, json.dumps(snapshot_codec.snapshot_value(record)) + '\n', new_file_mode=0o600)


def read_record(folder: Path) -> WaitRecord:
    return cast(WaitRecord, snapshot_codec.parse_snapshot_value(
        cast(object, json.loads((folder / RECORD_FILE).read_text())), WaitRecord))


def replace_program(module: str, arguments: list[str], status: int, held: str) -> None:
    """Replace the program and keep the process, its locks and its status descriptor. Return only by an OSError."""
    os.set_inheritable(status, True)
    os.environ[file_lock.HELD_FDS_ENV] = held
    _ = sys.stdout.flush()
    _ = sys.stderr.flush()
    try:
        os.execv(sys.executable, [sys.executable, '-m', module, *arguments])
    finally:
        os.set_inheritable(status, False)
        _ = os.environ.pop(file_lock.HELD_FDS_ENV, None)


def box_state(reply: dict[str, object], instance: str) -> str:
    """Return the state that AWS gives for this box, or an empty text for each other reply."""
    match reply:
        case {'Reservations': [{'Instances': [{'InstanceId': str(name), 'State': {'Name': str(state)}}]}]} if name == instance:
            return state
        case _:
            return ''


class BoxWait:
    """Read the box log until the controller must act."""

    def __init__(self, folder: Path, record: WaitRecord, *, clock: Callable[[], float] = time.time) -> None:
        self.folder: Path = folder
        self.record: WaitRecord = record
        self.clock: Callable[[], float] = clock
        self.api: AwsCli = AwsCli(record.profile, record.api_region, record.api_timeout_s)
        self.artifacts: s3_presign.Reader = s3_presign.Reader(self.api, self.credentials)
        self.calls: list[GateAwsCliCall] = list(record.calls)
        self.running_seen_at: int = record.running_seen_at

    def call(self, operation: str, *arguments: str, api: AwsCli, service: str = 'ec2') -> dict[str, object]:
        started_at, started = self.clock(), time.monotonic()
        try:
            return api.call(operation, *arguments, service=service)
        finally:
            self.calls.append(GateAwsCliCall(service, operation, started_at, started_at + time.monotonic() - started))

    def credentials(self) -> s3_presign.SigningKey:
        return s3_presign.signing_key(self.call('export-credentials', '--format', 'process', api=self.api, service='configure'))

    def controller_needed(self) -> bool:
        """Read the box once. Leave each fact that needs the controller unread, so the controller reads it again."""
        watch, page = self.record.watch, self.record.page
        values = conf.read_or_repository('cloud_gate')
        now = time.monotonic()
        if self.clock() >= self.record.expires or (watch.result_deadline is not None and now >= watch.result_deadline):
            return True
        if now >= watch.next_instance_check:
            try:
                reply = self.call('describe-instances', '--instance-ids', watch.instance, api=self.api.in_region(watch.region))
                state = box_state(reply, watch.instance)
                if state not in ('pending', 'running'):
                    return True
                if state == 'running':
                    self.running_seen_at = int(self.clock())
                watch.ec2_outage.reset()
            except subprocess.TimeoutExpired:
                pass
            except AwsUnavailable as error:
                if not watch.ec2_outage.retry_after_failure(error, self.clock()):
                    return True
            watch.next_instance_check = now + values.whole('instance_check_s')
        prefix = f'artifacts/{self.record.attempt}/'
        try:
            etags = self.artifacts.etags(watch.bucket, prefix)
            if {prefix + 'boot-error.json', prefix + 'result.json'} & etags.keys():
                return True
            log_etag = etags.get(prefix + 'gate.log', '')
            watch.saw_log(log_etag, now)
            if watch.silent_s(now) >= watch.unreachable_wait_s:
                return True
            if (log_etag and log_etag != watch.downloaded_log_etag
                    and self.artifacts.download(watch.bucket, prefix + 'gate.log', self.folder / 'gate.log')):
                log = page.publish_log(self.folder, self.clock())
                if log.final or log.notice:
                    return True
                watch.downloaded_log_etag = log_etag
                if self.record.limit_s and watch.test_deadline is None and log.runner:
                    watch.start_tests(time.monotonic(), self.record.limit_s, values.number('result_margin_s'))
            watch.s3_outage.reset()
        except subprocess.TimeoutExpired:
            # Time when S3 cannot be read is not silence from the box.
            watch.last_answer = now
        except AwsUnavailable as error:
            watch.last_answer = now
            if not watch.s3_outage.retry_after_failure(error, self.clock()):
                print(f'Cloud gate wait: the controller continues after this S3 failure: {error}', flush=True)
                return True
        return False

    def wait(self) -> None:
        try:
            while not self.controller_needed():
                time.sleep(conf.read_or_repository('cloud_gate').number('result_poll_s'))
        finally:
            self.artifacts.close()


def wait_for_controller(folder: Path) -> None:
    """Wait until the controller must act, and save what this program saw. The first record stays complete without it."""
    record = read_record(folder)
    box = BoxWait(folder, record)
    try:
        box.wait()
    finally:
        save_record(folder, replace(record, calls=tuple(box.calls), running_seen_at=box.running_seen_at))


def main() -> int:
    # A stop ends this process at once, as it ends the controller. The unit's cleanup then ends the box.
    _ = signal.signal(signal.SIGINT, signal.SIG_DFL)
    folder, status, arguments = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3:]
    held = os.environ.pop(file_lock.HELD_FDS_ENV, '')
    os.set_inheritable(status, False)
    try:
        wait_for_controller(folder)
    except Exception:
        # The controller reads the box again and decides.
        traceback.print_exc()
    replace_program(CONTROLLER_MODULE, [RESUME, str(status), *arguments], status, held)
    return 1


if __name__ == '__main__':
    sys.exit(main())
