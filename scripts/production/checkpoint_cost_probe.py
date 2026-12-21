"""Measure one checkpoint module per interpreter inside the AWS copy."""

from __future__ import annotations

import inspect
import json
import os
import resource
import runpy
import selectors
from contextlib import ExitStack, nullcontext
from pathlib import Path
import subprocess
import sys
import time
import unittest
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import wraps
from typing import NamedTuple, TypedDict, cast, final


def seconds(usage: resource.struct_rusage) -> float:
    return usage.ru_utime + usage.ru_stime


def command(args: object) -> str:
    if not isinstance(args, (list, tuple)) or not args:
        return "shell"
    words = [str(word) for word in cast(list[object], args)]
    name = os.path.basename(words[0])
    if name == "git":
        rest = iter(words[1:])
        for word in rest:
            if word in ("-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"):
                _ = next(rest, "")
            elif not word.startswith("-"):
                return "git " + word
        return "git options"
    if (name.startswith("python") or name == "py") and len(words) > 1:
        return "python " + os.path.basename(words[1])
    return name


SCRIPTS = str(Path(__file__).resolve().parents[1]) + "/"
HELPERS = {"git", "good", "local_git", "run_git", "run", "interruptible", "<lambda>", "forked_main",
           "Popen", "launch", "run_command", "git_output", "checked_git", "check_output"}
PARTS = ("imports", "seed", "setup", "cleanup", "body_git", "cli", "cli_git", "other", "body")


class Call(NamedTuple):
    phase: str
    label: str
    site: str
    caller: str


def locate(phase: str, label: str) -> Call:
    frame = inspect.currentframe()
    site = "unknown"
    first = None
    while frame:
        code = frame.f_code
        path = code.co_filename
        if (path.startswith(SCRIPTS) and path != __file__ and code.co_name.lstrip("_") not in HELPERS
                and code is not first):
            location = f"scripts/{path[len(SCRIPTS):]}:{frame.f_lineno} {code.co_name}"
            if first is not None:
                return Call(phase, label, site, location)
            site, first = location, code
        frame = frame.f_back
    return Call(phase, label, site, "")


@final
class Meter:
    def __init__(self) -> None:
        self.phase = "imports"
        self.start = 0.0
        self.own = defaultdict[str, float](float)
        self.child = defaultdict[Call, float](float)
        self.calls = Counter[Call]()
        self.count = Counter[str]()
        self.launched: dict[int, Call] = {}
        self.overhead = 0.0
        self.popen = cast(Callable[..., None], subprocess.Popen.__init__)
        self.fork = os.fork
        self.record = True

    def shift(self, phase: str) -> None:
        now = time.process_time()
        self.own[self.phase] += now - self.start
        self.phase = phase
        self.start = now

    def wrap(self, function: Callable[..., object], phase: str) -> Callable[..., object]:
        @wraps(function)
        def call(*args: object, **kwargs: object) -> object:
            previous = self.phase
            if previous == phase:
                return function(*args, **kwargs)
            self.shift(phase)
            self.count[phase] += 1
            try:
                return function(*args, **kwargs)
            finally:
                self.shift(previous)

        return call

    def launch(self, process: subprocess.Popen[bytes], args: object, *extra: object, **kwargs: object) -> None:
        self.popen(process, args, *extra, **kwargs)
        if not self.record:
            return
        start = time.thread_time()
        self.launched[process.pid] = locate(self.phase, command(args))
        self.charge(start)

    def charge(self, start: float) -> None:
        elapsed = time.thread_time() - start
        self.overhead += elapsed
        self.own[self.phase] -= elapsed

    def start_fork(self) -> int:
        pid = self.fork()
        if pid and self.record:
            start = time.thread_time()
            frame = inspect.currentframe()
            name = frame.f_back.f_code.co_name if frame and frame.f_back else "unknown"
            del frame
            self.launched[pid] = locate(self.phase, "fork " + name)
            self.charge(start)
        else:
            # The parent measures the whole child tree with wait4.
            self.record = False
        return pid

    def reap(self, pid: int, options: int) -> tuple[int, int]:
        actual, status, usage = os.wait4(pid, options)
        if self.record and actual and (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
            start = time.thread_time()
            key = self.launched.pop(actual, None) or locate(self.phase, "adopted")
            self.child[key] += seconds(usage)
            self.calls[key] += 1
            self.charge(start)
        return actual, status

    @staticmethod
    def set_wait(wait: Callable[[int, int], tuple[int, int]]) -> None:
        setattr(os, "waitpid", wait)
        safe: object = vars(subprocess).get("_del_safe")
        if safe is not None:
            setattr(safe, "waitpid", wait)

    def install(self) -> None:
        from scripts.production import merge_checkpoint_test_support as support

        @wraps(self.popen)
        def launch(process: subprocess.Popen[bytes], args: object, *extra: object, **kwargs: object) -> None:
            self.launch(process, args, *extra, **kwargs)

        def install(owner: object, name: str, phase: str) -> None:
            method = cast(Callable[..., object], getattr(owner, name))
            setattr(owner, name, self.wrap(method, phase))

        install(support, "invoke_checkpoint", "cli")
        fixture = support.MergeCheckpointFixture
        seed = cast(Callable[..., object], getattr(fixture.setUpClass, "__func__"))
        setattr(fixture, "setUpClass", classmethod(self.wrap(seed, "seed")))
        for name in ("_callSetUp", "_callTearDown", "doCleanups"):
            install(unittest.TestCase, name, "cleanup" if name != "_callSetUp" else "setup")
        install(fixture, "setUp", "setup")
        cleanup = cast(Callable[..., object], getattr(fixture.doClassCleanups, "__func__"))
        setattr(fixture, "doClassCleanups", classmethod(self.wrap(cleanup, "cleanup")))
        setattr(subprocess.Popen, "__init__", launch)
        setattr(os, "fork", self.start_fork)
        self.set_wait(self.reap)


class Sample(TypedDict):
    module: str
    tests: int
    failures: int
    parts: dict[str, tuple[float, int]]
    commands: list[tuple[Call, float, int]]
    measured: float
    overhead: float


def report(meter: Meter, name: str, result: unittest.TestResult) -> str:
    meter.shift("output")
    own = seconds(resource.getrusage(resource.RUSAGE_SELF))
    children = seconds(resource.getrusage(resource.RUSAGE_CHILDREN))
    startup = cast(float, getattr(sys.modules["__main__"], "startup_cpu_s", 0.0))
    cpu = meter.own.copy()
    counts = meter.count.copy()
    cpu["imports"] += startup
    counts["imports"] = 1
    counts["body"] = result.testsRun
    for call, cost in meter.child.items():
        phase = call.phase
        if phase in ("seed", "setup", "cleanup", "imports"):
            cpu[phase] += cost
        else:
            part = phase + "_git" if call.label.startswith("git ") else "other"
            cpu[part] += cost
            counts[part] += meter.calls[call]
    cpu["body"] += children - sum(meter.child.values())
    sample = Sample(
        module=name, tests=result.testsRun,
        failures=len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses),
        parts={part: (cpu[part], counts[part]) for part in PARTS},
        commands=[(call, cost, meter.calls[call]) for call, cost in meter.child.items()],
        measured=own + startup + children, overhead=meter.overhead,
    )
    return json.dumps(sample, separators=(",", ":"))


def compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def emit(group: str, rows: list[object]) -> None:
    part = 1
    chunk: list[object] = []
    for row in rows:
        if len(compact(chunk + [row])) > 3900:
            print("CHECKPOINT_TOTAL", compact({"group": group, "part": part, "rows": chunk}), flush=True)
            part += 1
            chunk = []
        chunk.append(row)
    print("CHECKPOINT_TOTAL", compact({"group": group, "part": part, "rows": chunk}), flush=True)


@final
class Totals:
    def __init__(self) -> None:
        self.cpu = defaultdict[tuple[str, ...], float](float)
        self.count = Counter[tuple[str, ...]]()
        self.overhead = 0.0
        self.runner = 0.0
        self.worst = (0.0, "", 0.0)
        self.raw = (0.0, "")

    def add(self, sample: Sample, total: float, status: int) -> None:
        parts = sample["parts"]
        overhead = sample["overhead"]
        self.overhead += overhead
        # The outer job also includes the supervisor and the time after the sample.
        runner = total - sample["measured"]
        self.runner += runner
        gap = total - sum(value[0] for value in parts.values())
        self.raw = max(self.raw, (100 * abs(gap) / total, sample["module"]))
        difference = abs(gap - overhead - runner)
        self.worst = max(self.worst, (100 * difference / total, sample["module"], difference))
        print("CHECKPOINT_COST", compact(dict(module=sample["module"], tests=sample["tests"],
              failures=sample["failures"], status=status, total_s=round(total, 2),
              overhead=round(overhead, 2), runner=round(runner, 2),
              parts=[(round(cost, 2), count) for cost, count in parts.values()])), flush=True)
        for name, (cost, count) in parts.items():
            self.cpu["parts", name] += cost
            self.count["parts", name] += count
        for (phase, label, site, caller), cost, count in sample["commands"]:
            keys: list[tuple[str, ...]] = [("git", label[4:]) if label.startswith("git ") else ("other", label),
                                           ("sites", label, phase, site)]
            if caller:
                keys.append(("pairs", label, phase, site + " < " + caller))
            for key in keys:
                self.cpu[key] += cost
                self.count[key] += count

    def finish(self) -> None:
        for group, limit in (("parts", None), ("git", None), ("other", None), ("sites", 50), ("pairs", 25)):
            keys = [key for key in self.cpu if key[0] == group]
            if group != "parts":
                keys.sort(key=self.cpu.__getitem__, reverse=True)
            emit(group, [(*key[1:], round(self.cpu[key], 2), self.count[key]) for key in keys[:limit]])
        percent, module, difference = self.worst
        print("CHECKPOINT_TOTAL", compact(dict(group="check", module=module, max_pct=round(percent, 6),
              raw_pct=round(self.raw[0], 4), raw_module=self.raw[1],
              diff_s=round(difference, 6), overhead_s=round(self.overhead, 2), runner_s=round(self.runner, 2))), flush=True)


def measure(name: str) -> int:
    # The runner forks before discovery. Install the meter only in the test process.
    meter: Meter
    load = unittest.defaultTestLoader.loadTestsFromNames
    run = cast(Callable[..., unittest.TestResult], unittest.TextTestRunner.run)

    def discover(names: list[str]) -> unittest.TestSuite:
        nonlocal meter
        delattr(unittest.defaultTestLoader, "loadTestsFromNames")
        meter = Meter()
        meter.install()
        return load(names)

    def measured(runner: object, suite: unittest.TestSuite) -> unittest.TestResult:
        setattr(unittest.TextTestRunner, "run", run)
        meter.shift("body")
        result = run(runner, suite)
        print("CHECKPOINT_COST", report(meter, name, result), flush=True)
        return result

    setattr(unittest.defaultTestLoader, "loadTestsFromNames", discover)
    setattr(unittest.TextTestRunner, "run", measured)
    runner = Path(__file__).parents[1] / "test_times/module_run.py"
    _ = runpy.run_path(str(runner), run_name="__main__")
    return 0


def box(parent: Path, paths: list[str]) -> int:
    from scripts.lib import build_folders
    from scripts.production import gate

    repo = Path.cwd()
    root = gate.gate_suite_parent(repo, gate.GateBoxParent(parent))
    info = root.stat()
    boundary = (build_folders.verified_guest_removal_root(root, (info.st_dev, info.st_ino))
                if build_folders.gate_module_mount(root) != root else nullcontext())
    failed = False
    totals = Totals()
    with (build_folders.use_gate_publication_root(root), build_folders.use_box_publication_home(Path.home()),
          boundary, gate.private_gate_recovery(repo, root) as recovery,
          gate.gate_temporary(recovery, "g", root) as temporary, ExitStack() as folders,
          selectors.DefaultSelector() as ready):
        environment = dict(os.environ, TMPDIR=str(temporary), BUILDLOG_CALLER=gate.SuiteMode.GATE.value)
        environment[gate.GUEST_GATE_PARENT_PID] = str(os.getpid())
        _ = environment.pop("PYTHONPATH", None)
        _ = environment.pop("PYTHONPYCACHEPREFIX", None)
        gate.compile_bytecode(repo)
        python = os.environ.get("GATE_PYTHON", str(gate.python_shim(repo)))
        pending = list(enumerate(paths))
        running: dict[int, gate.RunningGateJob] = {}
        try:
            while pending or running:
                while pending and len(running) < 16:
                    index, relative = pending.pop()
                    path = repo / relative
                    spec = build_folders.BuildFolderSpec(kind="tool", parent=temporary,
                                                         purpose=f"m{index:04x}", suffix_length=0)
                    cleanup = folders.enter_context(ExitStack())
                    folder = cleanup.enter_context(build_folders.temporary_build_folder(spec))
                    child = gate.test_module_environment(folder, environment)
                    argv = [python, "-m", "scripts.production.checkpoint_cost_probe", str(path.parent), path.name]
                    job = gate.start_gate_job("production", path, argv, repo, child, folder / "output.log")
                    job.folder_cleanup = cleanup
                    descriptor = os.pidfd_open(job.process.pid)
                    _ = cleanup.callback(os.close, descriptor)
                    running[descriptor] = job
                    _ = ready.register(descriptor, selectors.EVENT_READ)
                for key, events in ready.select():
                    del events
                    _ = ready.unregister(key.fd)
                    job = running.pop(key.fd)
                    gate.reap_gate_job(job, block=True)
                    outcome = gate.finish_gate_job(job, job.process.returncode)
                    line = next((line for line in outcome.output.splitlines() if line.startswith("CHECKPOINT_COST ")), "")
                    if line:
                        totals.add(cast(Sample, json.loads(line.split(" ", 1)[1])), job.cpu_seconds, outcome.returncode)
                    if outcome.tripwire_tripped or not line:
                        print(outcome.output[-500:], file=sys.stderr, flush=True)
                        return 1
                    failed |= bool(outcome.returncode)
        finally:
            if running:
                gate.stop_gate_jobs(list(running.values()))
    totals.finish()
    return int(failed)


def main(names: list[str]) -> int:
    if names[0] == "--box":
        return box(Path(names[1]), names[2:])
    return measure(names[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
