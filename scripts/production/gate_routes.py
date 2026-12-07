"""Types shared by the gate CLI and remote routes."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, override

from scripts.build_queue.admission_jobs import GateJobNotRecorded, StepJob
from scripts.lib.build_steps import GATE_RESULT_UNKNOWN_STATUS, MAC_LINUX_PRELAUNCH_REFUSED_STATUS
from scripts.production.gate_modules import GateRefused
from scripts.test_times import gate_record

if TYPE_CHECKING:
    from scripts.build_queue import placement


class GatePlacementIncomplete(GateRefused, ABC):
    """The placed gate gave no test verdict."""

    @property
    @abstractmethod
    def status(self) -> int: ...


class GateTookNoRun(GatePlacementIncomplete):
    """The assigned target did not start the tests."""

    @property
    @override
    def status(self) -> int:
        return MAC_LINUX_PRELAUNCH_REFUSED_STATUS


class GateResultUnknown(GatePlacementIncomplete):
    """The assigned target could have started tests without giving a verdict."""

    @property
    @override
    def status(self) -> int:
        return GATE_RESULT_UNKNOWN_STATUS


class SuiteMode(Enum):
    """Choose the step and whether the runner selects affected modules."""
    GATE = "gate"
    TARGETED = "test-affected"


class GateJobKind(Enum):
    TEST_MODULE = auto()
    TYPE_CHECK = auto()
    RUNNER_FAILURE = auto()


@dataclass(frozen=True)
class AllModules:
    """Run every discovered module."""


@dataclass(frozen=True)
class SelectedModules:
    """Run the paths selected on natedev, including a certified empty selection."""
    paths: tuple[str, ...]


@dataclass(frozen=True)
class TreeSelection:
    """Hold selected paths and the Git tree that the selection read."""
    paths: tuple[str, ...]
    tree: str


@dataclass(frozen=True)
class RecordSelection:
    """Name the selection that a guest run writes in its gate_run record, as a natedev run does (List 1006)."""
    name: Literal["full", "affected"]


@dataclass(frozen=True)
class NoGateRecord:
    """Write no gate_run record: a named run, or a run that starts no test module."""


class ModuleCoverage(Enum):
    COMPLETE = auto()
    SUBSET = auto()


ALL_MODULES = AllModules()


@dataclass(frozen=True)
class GateJobResult:
    suite: str
    module: str
    returncode: int
    seconds: float
    output: str
    killed_for: str = ""
    tripwire_tripped: bool = False
    kind: GateJobKind = GateJobKind.TEST_MODULE
    cpu_seconds: float = 0.0
    times: gate_record.ModuleTimes | gate_record.NoModuleTimes | gate_record.TimingNotApplicable = gate_record.NoModuleTimes("job has no timing data")
    peak_mib: float = 0.0
    restart: Literal["", "hold"] = ""
    memory_stopped: bool = False
    wall_clock: gate_record.WallClockSpan | gate_record.WallClockNotRecorded = field(
        default=gate_record.WallClockNotRecorded("job did not run"), kw_only=True)

    @property
    def name(self) -> str:
        return f"{self.suite}/{self.module}"

    @property
    def ordinary_failure(self) -> bool:
        return (self.kind is GateJobKind.TEST_MODULE and self.returncode != 0
                and not self.killed_for and not self.tripwire_tripped
                and not self.memory_stopped and not self.restart)


class GateStop(Enum):
    NO_CONFIRMED_RED = auto()


@dataclass(frozen=True)
class ModuleDidNotRun:
    name: str


@dataclass(frozen=True)
class GateStoppedOnRed:
    red: tuple[str, ...]
    did_not_run: tuple[ModuleDidNotRun, ...]

    def report(self) -> str:
        return "\n".join([*(f"Red module: {name}" for name in self.red),
                          f"{len(self.did_not_run)} modules did not run"])

    def record(self) -> gate_record.StoppedOnRedRecord:
        return {"red": list(self.red), "did_not_run": [module.name for module in self.did_not_run]}


@dataclass(frozen=True)
class GateRun:
    jobs: tuple[GateJobResult, ...]
    seconds: float
    peak_memory_mib: float
    tests_reused: bool = False
    # A valid affected selection may have no test modules at all.
    selection_certified: bool = False
    executions: tuple[GateJobResult, ...] = ()
    time_limit_report: str = ""
    coverage: ModuleCoverage = field(default=ModuleCoverage.COMPLETE, kw_only=True)
    red_stop: GateStoppedOnRed | GateStop = field(default=GateStop.NO_CONFIRMED_RED, kw_only=True)

    def test_module_paths(self) -> tuple[str, ...]:
        names = tuple(job.name for job in self.jobs if job.kind is GateJobKind.TEST_MODULE)
        if isinstance(self.red_stop, GateStoppedOnRed):
            names += tuple(module.name for module in self.red_stop.did_not_run)
        return tuple(f"scripts/{name}" for name in names)

    @property
    def passed(self) -> bool:
        return ((bool(self.jobs) or self.tests_reused or self.selection_certified)
                and self.red_stop is GateStop.NO_CONFIRMED_RED
                and not self.time_limit_report and all(job.returncode == 0 for job in self.jobs))


@dataclass(frozen=True)
class GuestGateBlocked:
    """The gate cannot authorize a replacement for this guest attempt."""

    reason: str


class CloudGateRoute(Protocol):
    """Run the assigned AWS tests and identify the checked-out tree."""

    def working_tree(self, repo: Path) -> tuple[str, set[str]]: ...

    def route(self, repo: Path, *, mode: SuiteMode, full: bool, module_time_limit_s: float,
                       assignment: placement.PlacementAssignment, selected: AllModules | TreeSelection,
                       gate_job: StepJob | GateJobNotRecorded) -> GateRun: ...
