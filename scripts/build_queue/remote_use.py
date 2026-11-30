"""The use record of a remote gate run: vCPU count, memory use, pid, AWS region and Spot retry.

The guest gate on the Mac and the AWS gate write the record beside the placement sidecar.
The admission service reads it for each guest and scaler row on the Builds page.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import cast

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
class SpotRetry:
    """AWS ended the run's machine; the run continued on a new machine with the tests that had not passed.

    machines counts the machines AWS ended, lost_at is when it ended the last one,
    kept_modules counts the passed modules the new machine kept, and started_at is when the new machine began.
    """
    machines: int
    lost_at: float
    kept_modules: int
    started_at: float


@dataclass(frozen=True)
class RemoteUse:
    """The remote run reported this vCPU count, memory use in bytes, pid, AWS region and Spot retry at this time."""
    vcpus: int | UnknownVcpus
    used: int | UnknownUse
    pid: int | PidNotReported
    at: float
    region: str | RegionNotReported = RegionNotReported()
    spot: SpotRetry | NoSpotRetry = NoSpotRetry()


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
