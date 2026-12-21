"""Measure the launcher module in the AWS gate job that runs it."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from functools import wraps
import inspect
import json
import os
from pathlib import Path
import resource
import runpy
import statistics
import subprocess
import sys
import time
from typing import NamedTuple, TypedDict, cast, final
import unittest


SCRIPTS = str(Path(__file__).resolve().parents[1]) + "/"
PARTS = ("imports", "setUpModule", "setUpClass", "setUp", "body", "cleanup", "runner")
SAMPLE = "LAUNCHER_SAMPLE "


def seconds(usage: resource.struct_rusage) -> float:
    return usage.ru_utime + usage.ru_stime


def label(args: object) -> str:
    if not isinstance(args, (tuple, list)) or not args:
        return "shell"
    words = iter(cast(list[str | bytes | Path], args))
    program = os.path.basename(os.fsdecode(next(words)))
    if not (program.startswith("python") or program in {"py", "bash", "sh", "claude", "codex"}):
        return program
    for argument in words:
        word = os.fsdecode(argument)
        if word == "-m":
            return f"{program} -m {os.fsdecode(next(words, ''))}"
        if word == "-c":
            return f"{program} -c"
        if word in {"-W", "-X", "--check-hash-based-pycs"}:
            _ = next(words, "")
        elif not word.startswith("-"):
            return f"{program} {os.path.basename(word)}"
    return program


def site() -> str:
    frame = inspect.currentframe()
    while frame:
        code = frame.f_code
        path = code.co_filename
        if path.startswith(SCRIPTS) and path != __file__:
            return f"{path[len(SCRIPTS):]}:{frame.f_lineno} {code.co_name}"
        frame = frame.f_back
    return "unknown"


class Launch(NamedTuple):
    phase: str
    program: str
    site: str


@dataclass
class ChildCost:
    calls: int = 0
    cpu: float = 0.0
    split_calls: int = 0
    own_ticks: int = 0
    descendant_ticks: int = 0

    def split(self, pid: int) -> None:
        # Linux reports separate user and system ticks for the process and its reaped children.
        try:
            fields = Path(f"/proc/{pid}/stat").read_bytes().rsplit(b") ", 1)[1].split()
            user, system, child_user, child_system = map(int, fields[11:15])
        except (OSError, ValueError, IndexError):
            return
        self.split_calls += 1
        self.own_ticks += user + system
        self.descendant_ticks += child_user + child_system


class ModuleSample(TypedDict):
    tests: int
    parts: list[tuple[str, float, float, int]]
    children: list[tuple[str, str, str, int, float, int, int, int]]
    overhead: float
    unmatched: float
    pending: int


@final
class Meter:
    def __init__(self) -> None:
        self.phase = "runner"
        self.started = 0.0
        self.own = defaultdict[str, float](float)
        self.launched: dict[int, Launch] = {}
        self.costs = defaultdict[Launch, ChildCost](ChildCost)
        self.overhead = 0.0
        self.owner = os.getpid()
        self.wait4 = os.wait4

    def charge(self, start: float) -> None:
        elapsed = time.thread_time() - start
        self.overhead += elapsed
        self.own[self.phase] -= elapsed

    def shift(self, phase: str) -> None:
        now = time.process_time()
        self.own[self.phase] += now - self.started
        self.started = now
        self.phase = phase

    @contextmanager
    def part(self, phase: str) -> Generator[None]:
        previous = self.phase
        self.shift(phase)
        try:
            yield
        finally:
            self.shift(previous)

    def reap(self, pid: int, options: int) -> tuple[int, int, resource.struct_rusage]:
        if os.getpid() != self.owner:
            return self.wait4(pid, options)
        # Read the completed process before wait4 removes its /proc entry.
        start = time.thread_time()
        exited = 0
        if pid > 0 and options in (0, os.WNOHANG):
            ready = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | options)
            if ready:
                exited = ready.si_pid
                if exited in self.launched:
                    self.costs[self.launched[exited]].split(exited)
        self.charge(start)
        actual, status, usage = self.wait4(pid, options)
        if actual and (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
            start = time.thread_time()
            launch = self.launched.pop(actual, None) or Launch(self.phase, "adopted", site())
            cost = self.costs[launch]
            cost.calls += 1
            cost.cpu += seconds(usage)
            self.charge(start)
        return actual, status, usage

    def install(self) -> None:
        initialize = cast(Callable[..., None], subprocess.Popen.__init__)
        fork = os.fork

        @wraps(initialize)
        def launch(process: subprocess.Popen[bytes], args: object, *extra: object, **kwargs: object) -> None:
            initialize(process, args, *extra, **kwargs)
            if os.getpid() == self.owner:
                start = time.thread_time()
                self.launched[process.pid] = Launch(self.phase, label(args), site())
                self.charge(start)

        def start_fork() -> int:
            pid = fork()
            if pid and os.getpid() == self.owner:
                start = time.thread_time()
                self.launched[pid] = Launch(self.phase, "fork", site())
                self.charge(start)
            return pid

        def waitpid(pid: int, options: int) -> tuple[int, int]:
            actual, status, _ = self.reap(pid, options)
            return actual, status

        setattr(subprocess.Popen, "__init__", launch)
        setattr(os, "fork", start_fork)
        setattr(os, "wait4", self.reap)
        setattr(os, "waitpid", waitpid)
        safe: object = vars(subprocess).get("_del_safe")
        if safe is not None:
            setattr(safe, "waitpid", waitpid)

        # module_run already wraps module and class fixtures, including their cleanups.
        runner = sys.modules["__main__"]
        trace = cast(Callable[[str, int], AbstractContextManager[None]], getattr(runner, "trace_fixture_shifts"))

        @contextmanager
        def fixture(name: str, index: int) -> Generator[None]:
            method = name.partition(" ")[0]
            with self.part(method if method in {"setUpModule", "setUpClass"} else "cleanup"), trace(name, index):
                yield

        setattr(runner, "trace_fixture_shifts", fixture)
        for name, phase in (("_callSetUp", "setUp"), ("_callTestMethod", "body"),
                            ("_callTearDown", "cleanup"), ("doCleanups", "cleanup")):
            method = cast(Callable[..., object], getattr(unittest.TestCase, name))
            setattr(unittest.TestCase, name, self.wrap(method, phase))

    def wrap(self, method: Callable[..., object], phase: str) -> Callable[..., object]:
        @wraps(method)
        def measured(*args: object, **kwargs: object) -> object:
            with self.part(phase):
                return method(*args, **kwargs)
        return measured

    def sample(self, tests: int) -> ModuleSample:
        self.shift("output")
        self.own["runner"] += cast(float, getattr(sys.modules["__main__"], "startup_cpu_s"))
        child_cpu = defaultdict[str, float](float)
        calls = Counter[str]()
        for launch, cost in self.costs.items():
            child_cpu[launch.phase] += cost.cpu
            calls[launch.phase] += cost.calls
        return ModuleSample(tests=tests,
            parts=[(phase, self.own[phase], child_cpu[phase], calls[phase]) for phase in PARTS],
            children=[(key.phase, key.program, key.site, cost.calls, cost.cpu, cost.split_calls,
                       cost.own_ticks, cost.descendant_ticks) for key, cost in self.costs.items()],
            overhead=self.overhead, pending=len(self.launched),
            unmatched=seconds(resource.getrusage(resource.RUSAGE_CHILDREN)) - sum(child_cpu.values()))


def measure() -> None:
    load = unittest.defaultTestLoader.loadTestsFromNames
    run = cast(Callable[..., unittest.TestResult], unittest.TextTestRunner.run)
    meter: Meter

    def discover(names: list[str]) -> unittest.TestSuite:
        nonlocal meter
        delattr(unittest.defaultTestLoader, "loadTestsFromNames")
        meter = Meter()
        start = time.thread_time()
        meter.install()
        meter.charge(start)
        with meter.part("imports"):
            return load(names)

    def measured(runner: object, suite: unittest.TestSuite) -> unittest.TestResult:
        setattr(unittest.TextTestRunner, "run", run)
        result = run(runner, suite)
        print(SAMPLE + json.dumps(meter.sample(result.testsRun), separators=(",", ":")), flush=True)
        return result

    setattr(unittest.defaultTestLoader, "loadTestsFromNames", discover)
    setattr(unittest.TextTestRunner, "run", measured)
    _ = runpy.run_path(str(Path(__file__).with_name("module_run.py")), run_name="__main__")


def start_median(repo: Path, argv: list[str]) -> float:
    samples: list[float] = []
    for _ in range(20):
        with subprocess.Popen(argv, cwd=repo, stdout=subprocess.DEVNULL) as child:
            _, status, usage = os.wait4(child.pid, 0)
            child.returncode = os.waitstatus_to_exitcode(status)
            if child.returncode:
                raise subprocess.CalledProcessError(child.returncode, argv)
            samples.append(seconds(usage))
    return statistics.median(samples)


def emit(group: str, rows: list[object]) -> None:
    # Keep each line below the box log's line limit.
    for offset in range(0, max(1, len(rows)), 10):
        print("LAUNCHER_TOTAL", json.dumps(dict(group=group, part=offset // 10 + 1, rows=rows[offset:offset + 10]),
                                           separators=(",", ":")), flush=True)


def publish(output: str, total: float, repo: Path, python: str) -> None:
    line = next((line for line in output.splitlines() if line.startswith(SAMPLE)), "")
    if not line:
        print('LAUNCHER_TOTAL {"group":"check","error":"missing module sample"}', flush=True)
        return
    sample = cast(ModuleSample, json.loads(line.removeprefix(SAMPLE)))
    parts = sample["parts"]
    emit("parts", [(phase, round(own, 6), round(child, 6), calls) for phase, own, child, calls in parts])
    for group in ("children", "sites"):
        totals = defaultdict[tuple[str, ...], ChildCost](ChildCost)
        for phase, program, location, calls, cpu, split, own, descendants in sample["children"]:
            key = (program,) if group == "children" else (phase, program, location)
            cost = totals[key]
            cost.calls += calls
            cost.cpu += cpu
            cost.split_calls += split
            cost.own_ticks += own
            cost.descendant_ticks += descendants
        ranked = sorted(totals.items(), key=lambda row: row[1].cpu, reverse=True)
        emit(group, [(*key, cost.calls, round(cost.cpu, 6), cost.split_calls, cost.own_ticks, cost.descendant_ticks)
                     for key, cost in ranked[:40]])
    measured = sum(own + child for _, own, child, _ in parts)
    print("LAUNCHER_TOTAL", json.dumps(dict(group="check", tests=sample["tests"], total_s=total,
          parts_s=round(measured, 6), diff_s=round(total - measured, 6), overhead_s=round(sample["overhead"], 6),
          residual_s=round(total - measured - sample["overhead"], 6), pending=sample["pending"],
          unmatched_s=round(sample["unmatched"], 6), ticks_per_s=os.sysconf("SC_CLK_TCK"))), flush=True)
    emit("starts", [(name, 20, round(start_median(repo, argv), 7)) for name, argv in (
        ("python import assign", [python, "-c", "import scripts.direct.assign"]), ("bash", ["bash", "-c", ":"]))])


if __name__ == "__main__":
    measure()
