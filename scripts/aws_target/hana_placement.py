"""Route Hana steps to the Hana GPU machine."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from scripts.build_targets.execution_transport import (
    ExecutionTransport as ExecutionTransport, SshCommandTransport as SshCommandTransport, HanaGpuNextestTransport,
)
from typing import TYPE_CHECKING, Protocol, cast
from scripts.aws_target.daily_limit import COUNTED_IN_DAILY_LIMIT, DailyLimitScope
from scripts.aws_target.gate_pin import NO_PIN, GatePin

if TYPE_CHECKING:
    from scripts.build_queue import placement
    from scripts.build_targets.target_config import SshTarget


@dataclass(frozen=True)
class HanaStepRefused:
    reason: str


class _PlacementAdapter(Protocol):

    def read_execution_transport(self, target: SshTarget) -> ExecutionTransport:
        ...

    def gpu_setup(self, transport: HanaGpuNextestTransport) -> tuple[str, ...] | HanaStepRefused:
        ...

    def open_setup(self, transport: HanaGpuNextestTransport) -> tuple[str, ...] | HanaStepRefused:
        ...

    def gpu_step(self, transport: HanaGpuNextestTransport, repository: str, package: str, kind: str,
                 command: tuple[str, ...]) -> placement.AllowedHost | placement.FixedExclusion:
        ...

    def run_gpu_assignment(self, assignment: placement.PlacementAssignment, repo: Path, package: str,
                           command: tuple[str, ...], result_file: Path, *, kind: str, pin: GatePin,
                           daily_limit: DailyLimitScope) -> int:
        ...


def _adapter() -> _PlacementAdapter:
    from importlib import import_module
    return cast(_PlacementAdapter, cast(object, import_module('scripts.aws_target.hana_placement_adapter')))


def read_execution_transport(target: SshTarget) -> ExecutionTransport:
    """Select the configured transport before reading SSH settings."""
    return _adapter().read_execution_transport(target)


def gpu_setup(transport: HanaGpuNextestTransport) -> tuple[str, ...] | HanaStepRefused:
    return _adapter().gpu_setup(transport)


def open_setup(transport: HanaGpuNextestTransport) -> tuple[str, ...] | HanaStepRefused:
    """Read the setup that the target needs for the work of its open lanes."""
    return _adapter().open_setup(transport)


def gpu_step(transport: HanaGpuNextestTransport, repository: str, package: str, kind: str,
             command: tuple[str, ...]) -> placement.AllowedHost | placement.FixedExclusion:
    return _adapter().gpu_step(transport, repository, package, kind, command)


def run_gpu_assignment(assignment: placement.PlacementAssignment, repo: Path, package: str,
                       command: tuple[str, ...], result_file: Path, *, kind: str = "test", pin: GatePin = NO_PIN,
                       daily_limit: DailyLimitScope = COUNTED_IN_DAILY_LIMIT) -> int:
    return _adapter().run_gpu_assignment(assignment, repo, package, command, result_file, kind=kind, pin=pin,
                                         daily_limit=daily_limit)
