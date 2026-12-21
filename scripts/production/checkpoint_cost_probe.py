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
from typing import cast, final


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


@final
class Meter:
    def __init__(self) -> None:
        self.phase = "imports"
        self.start = 0.0
        self.own = defaultdict[str, float](float)
        self.child = defaultdict[str, float](float)
        self.count = Counter[str]()
        self.launched: dict[int, str] = {}
        self.overhead = 0.0
        self.popen = cast(Callable[..., None], subprocess.Popen.__init__)
        self.fork = os.fork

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
        start = time.thread_time()
        self.launched[process.pid] = self.phase + "/" + command(args)
        self.overhead += time.thread_time() - start

    def start_fork(self) -> int:
        pid = self.fork()
        if pid:
            frame = inspect.currentframe()
            caller = frame.f_back if frame else None
            self.launched[pid] = self.phase + "/fork " + (caller.f_code.co_name if caller else "unknown")
        return pid

    def reap(self, pid: int, options: int) -> tuple[int, int]:
        actual, status, usage = os.wait4(pid, options)
        if actual and (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
            start = time.thread_time()
            key = self.launched.pop(actual, self.phase + "/adopted")
            self.child[key] += seconds(usage)
            self.count[key] += 1
            self.overhead += time.thread_time() - start
        return actual, status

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
        setattr(os, "waitpid", self.reap)
        safe: object = vars(subprocess).get("_del_safe")
        if safe is not None:
            setattr(safe, "waitpid", self.reap)


# Each row stores CPU seconds and a count. Command rows describe the same children as the parts.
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
    git = defaultdict[str, float](float)
    other = defaultdict[str, float](float)
    calls: Counter[str] = Counter()
    for key, cost in meter.child.items():
        phase, _, label = key.partition("/")
        count = meter.count[key]
        calls[label] += count
        if label.startswith("git "):
            git[label] += cost
        else:
            other[label] += cost
        if phase in ("seed", "setup", "cleanup", "imports"):
            cpu[phase] += cost
        else:
            part = phase + "_git" if label.startswith("git ") else "other"
            cpu[part] += cost
            counts[part] += count
    cpu["body"] += children - sum(meter.child.values())
    parts = ("imports", "seed", "setup", "cleanup", "body_git", "cli", "cli_git", "other", "body")
    return json.dumps({
        "module": name, "tests": result.testsRun, "skipped": len(result.skipped),
        "failures": len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses),
        "parts": {part: (round(cpu[part], 6), counts[part]) for part in parts},
        "git": {key[4:]: (round(cost, 6), calls[key]) for key, cost in git.items()},
        "other": {key: (round(cost, 6), calls[key]) for key, cost in other.items()},
        "self_s": own + startup, "children_s": children, "bookkeeping_s": meter.overhead,
        "unclassified_child_s": children - sum(meter.child.values()),
    }, separators=(",", ":"))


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
                    row = (cast(dict[str, object], json.loads(line.split(" ", 1)[1])) if line else
                           {"module": job.module, "failures": 1, "error": outcome.output[-400:]})
                    row.update(total_s=job.cpu_seconds, status=outcome.returncode)
                    print("CHECKPOINT_COST", json.dumps(row, separators=(",", ":")), flush=True)
                    if outcome.tripwire_tripped or not line:
                        print(outcome.output[-500:], file=sys.stderr, flush=True)
                        return 1
                    failed |= bool(outcome.returncode)
        finally:
            if running:
                gate.stop_gate_jobs(list(running.values()))
    return int(failed)


def main(names: list[str]) -> int:
    if names[0] == "--box":
        return box(Path(names[1]), names[2:])
    return measure(names[1])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
