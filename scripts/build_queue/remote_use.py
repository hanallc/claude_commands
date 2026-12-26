"""The use record of a remote gate run: vCPU count, memory use, pid, AWS region, Spot retry and box CPU.

The guest gate on the Mac and the AWS gate write the record beside the placement sidecar.
The admission service reads it for each guest and scaler row on the Builds page.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import cast

from scripts.build_queue import progress_profile as progress
from scripts.build_queue.snapshot_codec import parse_snapshot_value, snapshot_value
from scripts.lib.atomic_file import atomic_sample

SUFFIX = ".remote-use.json"


@dataclass(frozen=True)
class UnknownVcpus:
    """The remote run did not report its vCPU count."""


@dataclass(frozen=True)
class UnknownUse:
    """The remote run did not report its memory use."""


@dataclass(frozen=True)
class PidNotReported:
    """The remote run did not report its process id."""


@dataclass(frozen=True)
class RegionNotReported:
    """The remote run reported no AWS region: it is not on an AWS machine, or its record is older."""


@dataclass(frozen=True)
class NoSpotRetry:
    """The run is on its first AWS machine, or the run is not on AWS."""


@dataclass(frozen=True)
class LostMachine:
    """An earlier machine of the run: it ran from started_at to ended_at (0 when unknown).

    aws_ended is true when AWS ended it (a Spot interruption), and false for another machine failure.
    """
    started_at: float
    ended_at: float
    aws_ended: bool


@dataclass(frozen=True)
class SpotRetry:
    """The run's earlier machines ended; the run continued on a new machine with the tests that had not passed.

    lost lists each earlier machine, oldest first, and started_at is when the current machine began.
    """
    lost: tuple[LostMachine, ...]
    started_at: float


@dataclass(frozen=True)
class CpuNotReported:
    """The remote run reported no CPU sample: its box has not pushed a log yet, or the record is older."""


@dataclass(frozen=True)
class BoxCpu:
    """The busy percent of the whole box in its newest sample, and the mean of all its samples."""
    now: float
    average: float


@dataclass(frozen=True)
class RemoteUse:
    """The remote run reported this vCPU count, memory use in bytes, pid, AWS region, Spot retry and CPU at this time."""
    vcpus: int | UnknownVcpus
    used: int | UnknownUse
    pid: int | PidNotReported
    at: float
    region: str | RegionNotReported = RegionNotReported()
    spot: SpotRetry | NoSpotRetry = NoSpotRetry()
    cpu: BoxCpu | CpuNotReported = CpuNotReported()


@dataclass(frozen=True)
class NoRemoteUse:
    """The reason explains why no use record is available."""
    reason: str


NOT_READ = NoRemoteUse("the queue did not read a remote use record")


def use_path(sidecar: Path) -> Path:
    return sidecar.with_suffix(SUFFIX)


def publish(sidecar: Path, use: RemoteUse) -> None:
    atomic_sample(use_path(sidecar), json.dumps(snapshot_value(use), separators=(",", ":")))


def clear(sidecar: Path) -> None:
    use_path(sidecar).unlink(missing_ok=True)


def read(sidecar: Path) -> RemoteUse | NoRemoteUse:
    try:
        return cast(RemoteUse, parse_snapshot_value(cast(object, json.loads(use_path(sidecar).read_text())), RemoteUse))
    except FileNotFoundError:
        return NoRemoteUse("the remote run has not reported its use")
    except (OSError, ValueError, TypeError):
        return NoRemoteUse("the remote use record is unreadable")


def current_counter(sidecar: Path, consumed_at: float) -> progress.ProgressCounter | progress.NoCounter:
    """Read the counter only if this launch wrote it."""
    try:
        written = progress.progress_path(sidecar, "json").stat()
    except OSError:
        return progress.NoCounter()
    return progress.read_counter(sidecar) if progress.written_since(written, consumed_at) else progress.NoCounter()
