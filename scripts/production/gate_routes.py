"""Types shared by the gate CLI and remote routes."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum, StrEnum, auto
from pathlib import Path
import re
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
    EVIDENCE = "evidence-run"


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


class ModuleOutcome(StrEnum):
    PASSED = "passed"
    RED = "red"
    UNCONFIRMED = "unconfirmed"
    FLAKE = "flake"
    STOPPED = "stopped"
    DID_NOT_RUN = "did-not-run"


MODULE_OUTCOME_LINE = re.compile(r"Module outcome: (\S+) (" + "|".join(ModuleOutcome) + ")")
GATE_STOPPED_ON_RED = re.compile(r"^((?:Red module: \S+\n)+)(\d+) modules did not run$", re.MULTILINE)


def read_module_outcomes(output: str) -> dict[str, ModuleOutcome]:
    """Read the last block of module verdicts."""
    outcomes: dict[str, ModuleOutcome] = {}
    for line in reversed(output.splitlines()):
        if match := MODULE_OUTCOME_LINE.fullmatch(line):
            _ = outcomes.setdefault(match[1], ModuleOutcome(match[2]))
        elif outcomes:
            break
    return outcomes


def read_red_report(output: str) -> tuple[frozenset[str], int]:
    """Read the confirmed red names and the skipped count."""
    names: frozenset[str] = frozenset()
    count = 0
    for report in GATE_STOPPED_ON_RED.finditer(output):
        names = frozenset(line.removeprefix("Red module: ") for line in report[1].splitlines())
        count = int(report[2])
    return names, count


def report_module_outcomes(outcomes: dict[str, ModuleOutcome]) -> str:
    return "\n".join(f"Module outcome: {name} {outcome}" for name, outcome in outcomes.items())


def hold_stop_reason() -> str:
    from scripts.lib import machines

    alias = next(workstation.alias for workstation in machines.workstations() if workstation.platform == "linux")
    return f"{alias} hold"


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
    def stop_reason(self) -> str:
        if self.restart:
            return hold_stop_reason()
        if self.tripwire_tripped:
            return "tripwire"
        return self.killed_for or ("memory limit" if self.memory_stopped else "")

    @property
    def outcome(self) -> ModuleOutcome:
        if self.stop_reason:
            return ModuleOutcome.STOPPED
        return ModuleOutcome.UNCONFIRMED if self.returncode else ModuleOutcome.PASSED

    @property
    def ordinary_failure(self) -> bool:
        return self.kind is GateJobKind.TEST_MODULE and self.outcome is ModuleOutcome.UNCONFIRMED

    def execution_record(self) -> gate_record.Execution:
        return gate_record.Execution(self.suite, self.module, self.seconds, self.cpu_seconds,
                                     self.peak_mib, self.returncode, self.restart, self.times, self.output,
                                     wall_clock=self.wall_clock, stop_reason=self.stop_reason)


class GateStop(Enum):
    NO_CONFIRMED_RED = auto()


@dataclass(frozen=True)
class ModuleDidNotRun:
    name: str

    @property
    def kind(self) -> GateJobKind:
        return GateJobKind.TYPE_CHECK if self.name == "/".join(gate_record.TYPE_CHECK_JOB) else GateJobKind.TEST_MODULE


@dataclass(frozen=True)
class GateStoppedOnRed:
    red: tuple[str, ...]
    did_not_run: tuple[ModuleDidNotRun, ...]
    exceeded_rerun_limit: int | None = field(default=None, kw_only=True)

    def report(self) -> str:
        return "\n".join([*(f"Red module: {name}" for name in self.red),
                          f"{len(self.did_not_run)} modules did not run"])

    def record(self) -> gate_record.StoppedOnRedRecord:
        row: gate_record.StoppedOnRedRecord = {
            "red": list(self.red), "did_not_run": [module.name for module in self.did_not_run],
        }
        if self.exceeded_rerun_limit is not None:
            row["exceeded_rerun_limit"] = self.exceeded_rerun_limit
        return row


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
    deadline_waiting: tuple[ModuleDidNotRun, ...] = field(default=(), kw_only=True)
    reused_modules: tuple[gate_record.ReusedModule, ...] = field(default=(), kw_only=True)
    false_evidence: tuple[gate_record.ReusedModule, ...] = field(default=(), kw_only=True)

    @property
    def unstarted_modules(self) -> tuple[ModuleDidNotRun, ...]:
        if isinstance(self.red_stop, GateStoppedOnRed):
            return self.deadline_waiting + self.red_stop.did_not_run
        return self.deadline_waiting

    def test_module_paths(self) -> tuple[str, ...]:
        names = tuple(job.name for job in self.jobs if job.kind is GateJobKind.TEST_MODULE)
        names += tuple(module.name for module in self.unstarted_modules if module.kind is GateJobKind.TEST_MODULE)
        names += tuple(module.name for module in self.reused_modules)
        return tuple(f"scripts/{name}" for name in names)

    def module_report(self) -> str:
        outcomes = {job.name: "run" for job in self.jobs if job.kind is GateJobKind.TEST_MODULE}
        outcomes.update((module.name, f"reused from {module.source_run}") for module in self.reused_modules)
        outcomes.update((module.name, "did not run") for module in self.unstarted_modules)
        return "\n".join(f"Gate module: {name} {outcome}" for name, outcome in sorted(outcomes.items()))

    def module_outcomes(self) -> dict[str, ModuleOutcome]:
        first_attempt: dict[str, ModuleOutcome] = {}
        failures: dict[str, int] = {}
        for job in self.executions:
            if job.kind is GateJobKind.TEST_MODULE and not job.restart:
                _ = first_attempt.setdefault(job.name, job.outcome)
                if job.ordinary_failure:
                    failures[job.name] = failures.get(job.name, 0) + 1
        outcomes = {module.name: ModuleOutcome.DID_NOT_RUN for module in self.unstarted_modules}
        confirmed: set[str] = set(self.red_stop.red) if isinstance(self.red_stop, GateStoppedOnRed) else set()
        for job in self.jobs:
            if job.kind is not GateJobKind.TEST_MODULE:
                continue
            outcome = job.outcome
            first = first_attempt.get(job.name)
            if outcome is ModuleOutcome.UNCONFIRMED and job.name in confirmed:
                outcome = ModuleOutcome.RED
            elif first is ModuleOutcome.UNCONFIRMED:
                if outcome is ModuleOutcome.PASSED:
                    outcome = ModuleOutcome.FLAKE
                elif outcome is ModuleOutcome.UNCONFIRMED and failures[job.name] >= 2:
                    outcome = ModuleOutcome.RED
            outcomes[job.name] = outcome
        return outcomes

    @property
    def passed(self) -> bool:
        return ((bool(self.jobs or self.reused_modules) or self.tests_reused or self.selection_certified)
                and self.red_stop is GateStop.NO_CONFIRMED_RED
                and not self.time_limit_report and not self.deadline_waiting
                and all(job.outcome is ModuleOutcome.PASSED for job in self.jobs))

    @property
    def eligible_for_pass_ledger(self) -> bool:
        return self.passed and not self.reused_modules and ModuleOutcome.FLAKE not in self.module_outcomes().values()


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
