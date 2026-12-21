"""Measure one checkpoint module per interpreter inside the AWS copy."""

from __future__ import annotations

import inspect
import json
import os
import re
import resource
import runpy
import selectors
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
import subprocess
import sys
import time
import unittest
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from functools import wraps
from threading import local
from typing import NamedTuple, TypedDict, cast, final


def seconds(usage: resource.struct_rusage) -> float:
    return usage.ru_utime + usage.ru_stime


GIT_VALUES = {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"}
READS = {"merge-base", "diff", "log", "merge-tree", "rev-list", "cat-file", "show", "ls-tree", "rev-parse", "diff-tree"}
CLASSES = ("fixed", "fixed-writes", "refs", "stdin", "other")
REVISION = re.compile(r"[0-9a-fA-F]{40}(?:\^(?:\{tree\}|\{commit\}|[0-9]*)|~[0-9]+)*")
READ_FLAGS = {
    "--is-ancestor", "--octopus", "--independent", "--write-tree", "--name-only", "--name-status",
    "--raw", "--no-renames", "--ignore-submodules=none", "--no-diff-merges", "--quiet", "--exit-code",
    "--first-parent", "--reverse", "--topo-order", "--no-merges", "--merges", "--parents", "--ancestry-path",
    "--no-walk", "--no-walk=unsorted", "--no-commit-header", "--count", "--verify", "--revs-only",
    "--end-of-options", "--root", "--no-commit-id", "--full-tree", "-s", "-r", "-z", "-q", "-e", "-t", "-p",
}


def git_index(words: tuple[str, ...]) -> int:
    index = 1
    while index < len(words) and words[index].startswith("-"):
        index += 2 if words[index] in GIT_VALUES else 1
    return index


def command(words: tuple[str, ...]) -> str:
    if not words:
        return "shell"
    name = os.path.basename(words[0])
    if name == "git":
        index = git_index(words)
        return "git " + (words[index] if index < len(words) else "options")
    if (name.startswith("python") or name == "py") and len(words) > 1:
        return "python " + os.path.basename(words[1])
    return name


def classify(name: str, args: tuple[str, ...]) -> str:
    """Only known read options and explicit object IDs can prove a fixed question."""
    if name not in READS:
        return "other"
    options = args[:args.index("--")] if "--" in args else args
    paths = args[len(options) + 1:]
    if any(path.startswith(":(") and "attr:" in path for path in paths):
        return "refs"
    if "--stdin" in options or (name == "cat-file" and any(
            word.partition("=")[0] in {"--batch", "--batch-check", "--batch-command"} for word in options)):
        return "stdin"
    positive = negative = 0
    exclude = False
    remaining = iter(options)
    for word in remaining:
        if word == "--not" and name in {"rev-list", "log"}:
            exclude = not exclude
            continue
        if word == "-n" and name in {"rev-list", "log", "show"}:
            if not next(remaining, "").isdigit():
                return "refs"
            continue
        if word == "--all" and name == "merge-base":
            # This option lists all best bases of the supplied commits. It does not select refs.
            continue
        if word in READ_FLAGS or re.fullmatch(r"-(?:n)?[0-9]+|--max-count=[0-9]+", word):
            continue
        if re.fullmatch(r"--(?:format|pretty)=(?:[^%]|%(?:[HhPsnB%]|c[It]|x[0-9a-fA-F]{2}))*", word):
            continue
        if name == "cat-file" and word in {"blob", "commit", "tree", "tag"} and not positive:
            continue
        revision, colon, _ = word.partition(":")
        if colon and name not in {"cat-file", "show", "rev-parse", "ls-tree", "diff", "diff-tree"}:
            return "refs"
        if ".." in revision and not colon and name in {"diff", "diff-tree", "log", "rev-list", "rev-parse", "show"}:
            ends = re.split(r"\.\.\.?", revision)
            if len(ends) != 2 or not all(REVISION.fullmatch(end) for end in ends):
                return "refs"
            positive += 2
        elif REVISION.fullmatch(revision.removeprefix("^")):
            if exclude != revision.startswith("^"):
                negative += 1
            else:
                positive += 1
        else:
            return "refs"
    if not positive or (negative and name not in {"rev-list", "log", "rev-parse", "show"}):
        return "refs"
    if name == "merge-base" and positive == 1 and "--independent" in options:
        return "fixed"
    if name in {"diff", "merge-base"} and positive < 2:
        return "refs"
    if name == "merge-tree":
        if "--write-tree" in options:
            return "fixed-writes" if positive == 2 else "refs"
        return "fixed" if positive == 3 else "refs"
    return "fixed"


def git_environment(environment: object) -> frozenset[tuple[str, str]]:
    source = os.environ if environment is None else cast(Mapping[str | bytes, str | bytes], environment)
    return frozenset((os.fsdecode(key), os.fsdecode(value)) for key, value in source.items()
                     if os.fsdecode(key).startswith("GIT_"))


def repository(prefix: tuple[str, ...], cwd: object) -> str:
    folder = Path.cwd() if cwd is None else Path(os.fsdecode(cast(str | bytes | Path, cwd)))
    directory = ""
    words = iter(prefix)
    for word in words:
        if word == "-C":
            folder /= next(words, "")
        elif word.startswith("-C"):
            folder /= word[2:]
        elif word == "--git-dir":
            directory = next(words, "")
        elif word.startswith("--git-dir="):
            directory = word.partition("=")[2]
        elif word in GIT_VALUES:
            _ = next(words, "")
    return os.path.realpath(folder / directory)


SCRIPTS = str(Path(__file__).resolve().parents[1]) + "/"
HELPERS = {"git", "good", "local_git", "run_git", "run", "interruptible", "<lambda>", "forked_main",
           "Popen", "launch", "run_command", "git_output", "checked_git", "check_output"}
PARTS = ("imports", "seed", "setup", "cleanup", "body_git", "cli", "cli_git", "other", "body")


class Call(NamedTuple):
    phase: str
    label: str
    site: str
    caller: str


class StdinSource(Enum):
    NO_INPUT = auto()


class Question(NamedTuple):
    repository: str
    args: tuple[str, ...]
    environment: frozenset[tuple[str, str]]
    stdin: str | bytes | StdinSource


@dataclass
class GitChild:
    call: Call
    kind: str
    question: Question
    launch_cpu: float
    read_cpu: float = 0.0
    communicated: bool = False
    reaped: bool = False
    cpu: float = 0.0


@dataclass
class RepeatCost:
    calls: int = 0
    cpu: float = 0.0
    repeats: int = 0
    repeat_cpu: float = 0.0
    after_fetch: int = 0

    def add(self, calls: int, cpu: float, repeats: int, repeat_cpu: float, after_fetch: int) -> None:
        self.calls += calls
        self.cpu += cpu
        self.repeats += repeats
        self.repeat_cpu += repeat_cpu
        self.after_fetch += after_fetch


class RepeatRow(NamedTuple):
    kind: str
    call: Call
    calls: int
    cpu: float
    repeats: int
    repeat_cpu: float
    after_fetch: int


def repeat_rows(runs: list[list[GitChild]]) -> list[RepeatRow]:
    costs = defaultdict[tuple[str, Call], RepeatCost](RepeatCost)
    for run in runs:
        seen: dict[Question, int] = {}
        generation = 0
        for child in run:
            if child.call.label in {"git fetch", "git pull", "git push"}:
                generation += 1
            if not child.reaped:
                continue
            previous = seen.get(child.question)
            seen[child.question] = generation
            repeated = previous is not None
            after = child.kind == "fixed" and repeated and previous != generation
            costs[child.kind, child.call].add(1, child.cpu, int(repeated), child.cpu if repeated else 0.0, int(after))
    return [RepeatRow(kind, call, cost.calls, cost.cpu, cost.repeats, cost.repeat_cpu, cost.after_fetch)
            for (kind, call), cost in costs.items()]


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
        self.thread = local()
        self.in_cli = False
        self.initial_git = git_environment(None)
        self.runs: list[list[GitChild]] = []
        self.git_children: dict[int, GitChild] = {}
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
            outer = phase == "cli" and not self.in_cli
            if outer:
                self.in_cli = True
                start = time.thread_time()
                self.runs.append([])
                self.charge(start)
            self.count[phase] += 1
            try:
                return function(*args, **kwargs)
            finally:
                if outer:
                    self.in_cli = False
                self.shift(previous)

        return call

    def launch(self, process: subprocess.Popen[bytes], args: object, *extra: object, **kwargs: object) -> None:
        before = time.thread_time()
        self.popen(process, args, *extra, **kwargs)
        if not self.record:
            return
        start = time.thread_time()
        words: tuple[str, ...] = ()
        if isinstance(args, (list, tuple)):
            words = tuple(os.fsdecode(word) for word in cast(tuple[str | bytes | Path, ...], args))
        call = locate(self.phase, command(words))
        self.launched[process.pid] = call
        if call.phase == "cli" and call.label.startswith("git "):
            index = git_index(words)
            cwd = kwargs.get("cwd", extra[8] if len(extra) > 8 else None)
            env = kwargs.get("env", extra[9] if len(extra) > 9 else None)
            question = Question(repository(words[1:index], cwd), words[1:],
                                git_environment(env) ^ self.initial_git, StdinSource.NO_INPUT)
            child = GitChild(call, classify(call.label[4:], words[index + 1:]), question, start - before)
            self.runs[-1].append(child)
            self.git_children[process.pid] = child
            if process.stdin is not None:
                # update-ref writes its transaction directly to the pipe.
                write = cast(Callable[[str | bytes], int], process.stdin.write)

                def record_write(data: str | bytes) -> int:
                    count = write(data)
                    started = time.thread_time()
                    if not child.communicated:
                        prior = child.question.stdin
                        chunk = data[:count]
                        if isinstance(prior, str) and isinstance(chunk, str):
                            chunk = prior + chunk
                        elif isinstance(prior, bytes) and isinstance(chunk, bytes):
                            chunk = prior + chunk
                        child.question = child.question._replace(stdin=chunk)
                    self.charge(started)
                    return count

                setattr(process.stdin, "write", record_write)
        self.charge(start)

    def charge(self, start: float) -> None:
        elapsed = time.thread_time() - start
        self.overhead += elapsed
        self.thread.overhead = self.thread_overhead() + elapsed
        self.own[self.phase] -= elapsed

    def thread_overhead(self) -> float:
        return cast(float, getattr(self.thread, "overhead", 0.0))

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
            if child := self.git_children.pop(actual, None):
                child.cpu = seconds(usage)
                child.reaped = True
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

        communicate = cast(Callable[..., object], subprocess.Popen.communicate)

        @wraps(communicate)
        def read(process: subprocess.Popen[bytes], *args: object, **kwargs: object) -> object:
            start = time.thread_time()
            child = self.git_children.get(process.pid)
            if child is None or not self.record:
                return communicate(process, *args, **kwargs)
            data = args[0] if args else kwargs.get("input")
            if isinstance(data, (str, bytes)):
                child.question = child.question._replace(stdin=data)
            child.communicated = True
            self.charge(start)
            before = time.thread_time()
            overhead = self.thread_overhead()
            try:
                return communicate(process, *args, **kwargs)
            finally:
                end = time.thread_time()
                child.read_cpu += end - before - (self.thread_overhead() - overhead)
                self.charge(end)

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
        setattr(subprocess.Popen, "communicate", read)
        setattr(os, "fork", self.start_fork)
        self.set_wait(self.reap)


class Sample(TypedDict):
    module: str
    tests: int
    failures: int
    parts: dict[str, tuple[float, int]]
    commands: list[tuple[Call, float, int]]
    repeats: list[RepeatRow]
    parent: tuple[int, float, float]
    measured: float
    overhead: float


def report(meter: Meter, name: str, result: unittest.TestResult) -> str:
    start = time.thread_time()
    repeats = repeat_rows(meter.runs)
    paired = [child for run in meter.runs for child in run if child.reaped and child.communicated]
    parent = (len(paired), sum(child.launch_cpu for child in paired), sum(child.read_cpu for child in paired))
    meter.charge(start)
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
        repeats=repeats, parent=parent, measured=own + startup + children, overhead=meter.overhead,
    )
    return json.dumps(sample, separators=(",", ":"))


def compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def lines(group: str, rows: list[object]) -> list[str]:
    chunks: list[list[object]] = [[]]
    for row in rows:
        if chunks[-1] and len(compact([*chunks[-1], row])) > 3900:
            chunks.append([])
        chunks[-1].append(row)
    return ["CHECKPOINT_TOTAL " + compact(dict(group=group, part=part, rows=chunk))
            for part, chunk in enumerate(chunks, 1)]


@final
class Totals:
    def __init__(self) -> None:
        self.cpu = defaultdict[tuple[str, ...], float](float)
        self.count = Counter[tuple[str, ...]]()
        self.overhead = 0.0
        self.runner = 0.0
        self.repeats = defaultdict[tuple[str, ...], RepeatCost](RepeatCost)
        self.parent_calls = 0
        self.launch_cpu = 0.0
        self.read_cpu = 0.0
        self.log_bytes = 0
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
        line = "CHECKPOINT_COST " + compact(dict(module=sample["module"], tests=sample["tests"],
              failures=sample["failures"], status=status, total_s=round(total, 2),
              overhead=round(overhead, 2), runner=round(runner, 2),
              parts=[(round(cost, 2), count) for cost, count in parts.values()]))
        print(line, flush=True)
        self.log_bytes += len(line) + 1
        parent_calls, launch, read = sample["parent"]
        self.parent_calls += parent_calls
        self.launch_cpu += launch
        self.read_cpu += read
        for kind, (_, label, site, caller), calls, cpu, repeats, repeat_cpu, after in sample["repeats"]:
            self.repeats["repeat", kind].add(calls, cpu, repeats, repeat_cpu, after)
            if kind in {"fixed", "fixed-writes"}:
                self.repeats["repeat_git", kind, label[4:]].add(calls, cpu, repeats, repeat_cpu, after)
            self.repeats["repeat_sites", kind, label[4:], site, caller].add(calls, cpu, repeats, repeat_cpu, after)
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
        required: list[str] = []
        optional: list[str] = []
        for group, limit in (("parts", None), ("git", None), ("other", None), ("sites", 50), ("pairs", 25)):
            keys = [key for key in self.cpu if key[0] == group]
            if group != "parts":
                keys.sort(key=self.cpu.__getitem__, reverse=True)
            output = required if group in {"parts", "git"} else optional
            output.extend(lines(group, [(*key[1:], round(self.cpu[key], 2), self.count[key]) for key in keys[:limit]]))
        classes = [self.repeats["repeat", kind] for kind in CLASSES]
        for group in ("repeat", "repeat_git", "repeat_sites"):
            rows = [(key, cost) for key, cost in self.repeats.items() if key[0] == group]
            rows.sort(key=lambda row: row[1].repeat_cpu, reverse=True)
            if group == "repeat_sites":
                rows = [(key, cost) for key, cost in rows if cost.repeats][:40]
            required.extend(lines(group, [(*key[1:], cost.calls, round(cost.cpu, 6), cost.repeats,
                                           round(cost.repeat_cpu, 6), cost.after_fetch) for key, cost in rows]))
        percent, module, difference = self.worst
        check = dict(group="check", module=module, max_pct=round(percent, 6),
                     raw_pct=round(self.raw[0], 4), raw_module=self.raw[1],
                     diff_s=round(difference, 6), overhead_s=round(self.overhead, 2), runner_s=round(self.runner, 2),
                     cli_git_diff_calls=self.count["parts", "cli_git"] - sum(cost.calls for cost in classes),
                     cli_git_diff_s=round(self.cpu["parts", "cli_git"] - sum(cost.cpu for cost in classes), 9),
                     parent_calls=self.parent_calls, launch_s=round(self.launch_cpu, 6), read_s=round(self.read_cpu, 6),
                     parent_s_per_git=round((self.launch_cpu + self.read_cpu) / self.parent_calls, 9)
                     if self.parent_calls else None)
        required.append("CHECKPOINT_TOTAL " + compact(check))
        if self.log_bytes + sum(len(line) + 1 for line in required + optional) <= 25_000:
            required.extend(optional)
        for line in required:
            print(line, flush=True)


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
