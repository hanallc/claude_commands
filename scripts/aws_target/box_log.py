"""Read the log of an AWS gate box and publish it for the Builds page."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
from typing import cast, final

from scripts.build_queue import cloud_progress, progress_profile, remote_use

# AWS gives a Spot box a notice two minutes before it ends the box. The log push writes the notice once,
# so natedev starts the next box before AWS ends this one.
SPOT_NOTICE_PREFIX = 'Spot notice: '


def spot_notice_code(text: str) -> str:
    """Return the Spot interruption code of the AWS notice in a box log, or an empty text when the log has none."""
    for line in text.splitlines():
        if not line.startswith(SPOT_NOTICE_PREFIX):
            continue
        try:
            notice = cast(object, json.loads(line.removeprefix(SPOT_NOTICE_PREFIX)))
        except ValueError:
            continue
        if isinstance(notice, dict):
            action = cast(dict[str, object], notice).get('action')
            return 'Server.SpotInstanceTermination' if action == 'terminate' else 'Server.SpotInstanceShutdown'
    return ''


@final
class ModuleProgress:
    """Keep the module total and the names of completed test modules."""
    _header = re.compile(r'Runner: ([0-9]{1,9}) modules, whole machine, [0-9]{1,9} CPUs')
    _result = re.compile(r'(\S.*) exit=-?[0-9]{1,9} seconds=[0-9]{1,12}\.[0-9]{1,9}(?: stopped)?')

    def __init__(self) -> None:
        self.total = 0
        self.finished: set[str] = set()

    def observe(self, line: str) -> None:
        start = self._header.fullmatch(line)
        if start:
            self.total = int(start[1])
        else:
            result = self._result.fullmatch(line)
            if result and result[1] != '/'.join(progress_profile.TYPE_CHECK_JOB):
                self.finished.add(result[1])

    def counter(self) -> progress_profile.ProgressCounter | progress_profile.NoCounter:
        if not self.total:
            return progress_profile.NoCounter('The box has no module counter yet')
        return progress_profile.ProgressCounter('modules', min(len(self.finished), self.total), self.total)


def log_progress(text: str) -> progress_profile.ProgressCounter | progress_profile.NoCounter:
    """Read module progress from the current box log."""
    progress = ModuleProgress()
    for line in text.splitlines():
        progress.observe(line)
    return progress.counter()


@dataclass
class BoxLog:
    """Keep the controller facts from one log download."""
    modules: ModuleProgress = field(default_factory=ModuleProgress)
    state: cloud_progress.CloudState = 'requesting'
    stage: str = 'launch'
    cpus: int = 0
    modules_started: bool = False
    failed: set[str] = field(default_factory=set)
    used: int | remote_use.UnknownUse = field(default_factory=remote_use.UnknownUse)
    pid: int | remote_use.PidNotReported = field(default_factory=remote_use.PidNotReported)
    busy: list[float] = field(default_factory=list)
    notice: str = ''
    runner: bool = False
    final: bool = False

    def observe(self, lines: Iterable[str]) -> None:
        previous = ''
        before = ''
        for number, raw in enumerate(lines):
            line = raw.removesuffix('\n')
            if number >= 3 and before == 'Cloud gate: uploading' and not previous and line.startswith('UTC: '):
                self.final = True
            before, previous = previous, line
            if not self.notice and line.startswith(SPOT_NOTICE_PREFIX):
                self.notice = spot_notice_code(line)
            if 'Runner: ' in line:
                self.runner = True
            if ' cpu_busy_percent=' in line:
                use = re.search(r' cpu_busy_percent=(\S+) memory_used_bytes=(\d+)$', line)
                if use:
                    self.used = int(use[2])
                    if re.fullmatch(r'\d+(?:\.\d+)?', use[1]):
                        self.busy.append(float(use[1]))
            if line.startswith('gate_pid=') and (pid := re.fullmatch(r'gate_pid=(\d+)', line)):
                self.pid = int(pid[1])
            for part in line.splitlines():
                self.observe_progress(part)

    def observe_progress(self, line: str) -> None:
        if self.state == 'requesting' and line.strip():
            self.state, self.stage = 'setup', ''
        if not self.modules_started and 'stage=' in line:
            named = re.fullmatch(r'(?:\S+ )?stage=(.+)', line)
            if named:
                self.stage = named[1]
                if self.stage.startswith('round '):
                    self.state = 'running'
        if line.startswith('Runner:') or ' exit=' in line:
            self.modules.observe(line)
        if line.startswith('Runner:'):
            start = re.fullmatch(r'Runner: \d+ modules, whole machine, (\d+) CPUs', line)
            if start:
                self.state, self.cpus = 'running', int(start[1])
                self.stage, self.modules_started = '', True
        if ' exit=' in line:
            result = re.fullmatch(r'(\S+) exit=(-?\d+) seconds=\d+\.\d+(?: stopped)?', line)
            if result:
                if int(result[2]):
                    self.failed.add(result[1])
                else:
                    self.failed.discard(result[1])
        if line == 'Cloud gate: uploading':
            self.state, self.stage = 'uploading', 'uploading'

    def progress(self, updated_at: float) -> cloud_progress.CloudProgress:
        return cloud_progress.CloudProgress(self.state, self.cpus, len(self.failed), updated_at, stage=self.stage)

    def cpu(self) -> remote_use.BoxCpu | remote_use.CpuNotReported:
        if not self.busy:
            return remote_use.CpuNotReported()
        return remote_use.BoxCpu(self.busy[-1], sum(self.busy) / len(self.busy))


def log_cloud_progress(text: str, size_vcpus: int, updated_at: float) -> cloud_progress.CloudProgress:
    log = BoxLog(cpus=size_vcpus)
    log.observe(text.splitlines(keepends=True))
    return log.progress(updated_at)


def log_box_use(text: str) -> tuple[int | remote_use.UnknownUse, int | remote_use.PidNotReported,
                                     remote_use.BoxCpu | remote_use.CpuNotReported]:
    log = BoxLog()
    log.observe(text.splitlines(keepends=True))
    return log.used, log.pid, log.cpu()


@dataclass(frozen=True)
class BoxPage:
    """The facts of one box that the Builds page shows beside its log."""
    sidecar: str
    vcpus: int
    region: str
    zone: str
    spot: remote_use.SpotRetry | remote_use.NoSpotRetry
    kept_modules: int

    def publish_log(self, folder: Path, now: float) -> BoxLog:
        log = BoxLog(cpus=self.vcpus)
        with (folder / 'gate.log').open() as stream:
            log.observe(stream)
        counter = log.modules.counter()
        if isinstance(counter, progress_profile.ProgressCounter):
            # The modules that passed on a box that AWS ended stay counted, so the row does not go back to 0.
            progress_profile.publish_counter(Path(self.sidecar), replace(counter, done=counter.done + self.kept_modules,
                                                                         total=counter.total + self.kept_modules))
        cloud_progress.publish(Path(self.sidecar), replace(log.progress(now), region=self.region, zone=self.zone))
        self.publish_use(log, now)
        return log

    def publish_use(self, log: BoxLog, now: float) -> None:
        """Give the Builds page row the box vCPU count, memory use, gate pid, AWS region and CPU, as a natedev row has its own.

        The memory use, the pid and the CPU come from the pushed box log; before the first push they are unknown.
        """
        vcpus: int | remote_use.UnknownVcpus = self.vcpus if self.vcpus > 0 else remote_use.UnknownVcpus()
        remote_use.publish(Path(self.sidecar), remote_use.RemoteUse(vcpus, log.used, log.pid, now, region=self.region,
                                                                    spot=self.spot, cpu=log.cpu()))
