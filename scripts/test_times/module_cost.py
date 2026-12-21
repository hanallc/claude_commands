#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Measure module CPU, process starts, successful execs and wall time on Linux."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import argparse
import ast
import codecs
import json
from collections.abc import Generator
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from dataclasses import asdict, dataclass
import io
from inspect import currentframe
import math
import os
from pathlib import Path
import re
import select
import shutil
import signal
import stat
from struct import Struct
import sys
from tempfile import TemporaryFile
import threading
import time
import traceback
from collections.abc import Sequence
from typing import Literal, TextIO, TypedDict, cast

from scripts.build_queue.queue_place import QueuePlace
from scripts.lib import build_folders, conf
from scripts.lib.descendants import adopt_descendants
from scripts.lib.terminal_cells import print_table, seconds
from scripts.production.gate import CHECKOUT_TEST_RUNS, CompileTotals, GateBoxParent, compile_bytecode, gate_suite_parent, test_module_environment
from scripts.test_times import task_cpu
from scripts.test_times.measurement_gate import MeasurementBlocked, measurement_child, measurement_place


STAGE_START = Struct("d")
# A test process outside a gate asks systemd for the deadline of its own direct test scope (sitecustomize).
SCOPE_CHECK_START = ["busctl", "--user", "--timeout=5s", "get-property", "org.freedesktop.systemd1"]
SCOPE_CHECK_UNIT = re.compile(r"/org/freedesktop/systemd1/unit/claude_2ddirect_2dtest_2d[0-9a-f]{32}_2escope")
SCOPE_CHECK_END = ["org.freedesktop.systemd1.Scope", "RuntimeMaxUSec", "KillSignal"]


def is_direct_scope_check(arguments: Sequence[str]) -> bool:
    """Match only the exact deadline check of a direct test scope, which a gate module does not run."""
    return (len(arguments) == len(SCOPE_CHECK_START) + 1 + len(SCOPE_CHECK_END)
            and list(arguments[:len(SCOPE_CHECK_START)]) == SCOPE_CHECK_START
            and SCOPE_CHECK_UNIT.fullmatch(arguments[len(SCOPE_CHECK_START)]) is not None
            and list(arguments[len(SCOPE_CHECK_START) + 1:]) == SCOPE_CHECK_END)


class MeasuredTest(TypedDict):
    test: str
    kind: Literal["test", "fixture"]
    cpu_s: float
    s: float


class TimeReport(TypedDict):
    tests: list[MeasuredTest]
    fixtures: list[MeasuredTest]


@dataclass(frozen=True)
class ModuleCost:
    module: str
    cpu_s: float
    wall_s: float
    test_status: int
    trace: task_cpu.TaskCPU
    tests: list[MeasuredTest]

    @property
    def passed(self) -> bool:
        return self.test_status == self.trace.status == 0

    def row(self) -> list[str]:
        status = "PASS" if self.passed else f"RED (test={self.test_status}, trace={self.trace.status})"
        return [self.module, seconds(self.cpu_s), str(self.trace.processes), str(self.trace.execs),
                seconds(self.wall_s), status]


@dataclass(frozen=True)
class StageTimeout:
    """A module whose time or trace stage passed the stage limit; it has no measures."""

    module: str
    stage: Literal["time", "trace"]
    limit_s: float

    @property
    def passed(self) -> bool:
        return False

    def row(self) -> list[str]:
        return [self.module, "-", "-", "-", "-", f"TIMEOUT ({self.stage} stage passed the {self.limit_s:g} s limit)"]


def runner_command(tree: Path, module: str) -> list[str]:
    folder, filename = module.rsplit("/", 1)
    return [sys.executable, str(tree / "scripts/test_times/module_run.py"), f"scripts/{folder}", filename]


def wait_for_stage(pid: int, deadline: float, timeout_s: float) -> tuple[int, float]:
    """Return the stage status and CPU after a bounded wait."""
    descriptor = os.pidfd_open(pid)
    try:
        ended = select.poll()
        ended.register(descriptor, select.POLLIN)
        if ended.poll(math.ceil(max(0, deadline - time.monotonic()) * 1000)):
            reaped, status, usage = os.wait4(pid, os.WNOHANG)
            if reaped and time.monotonic() < deadline:
                _ = task_cpu.reap_exited()
                return os.waitstatus_to_exitcode(status), usage.ru_utime + usage.ru_stime
    finally:
        os.close(descriptor)
    raise task_cpu.MeasurementTimeout(timeout_s, task_cpu.stop_pending())


def measure(tree: Path, module: str, timeout_s: float, stage_updates: int, place: QueuePlace | None, *,
            command_rows: bool, trace_only: bool = False) -> ModuleCost | StageTimeout:
    command = runner_command(tree, module)
    # Each module gets its folder under the gate's test-runs parent, as in a gate. A session caller's TMPDIR is a protected root.
    with build_folders.tool_folder("module-cost", gate_suite_parent(tree, box or CHECKOUT_TEST_RUNS)) as temporary:
        root = Path(temporary)
        environment = test_module_environment(root, dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        report = root / "times.json"
        environment["TEST_TIMES_OUT"] = str(report)
        _ = environment.pop("PYTHONPYCACHEPREFIX", None)
        # As in a gate: a caller's PYTHONPATH can load a startup hook that selects another checkout.
        _ = environment.pop("PYTHONPATH", None)
        lock_fd = build_folders.build_folder_lock_fd(root)
        environment, descriptors = measurement_child(place, environment, (lock_fd,))
        if trace_only:
            test_status, cpu_s, wall_s = 0, 0.0, 0.0
            tests: list[MeasuredTest] = []
        else:
            with (root / "time.log").open("w+") as output:
                started = time.monotonic()
                _ = os.write(stage_updates, STAGE_START.pack(started))
                print(f"{module}: starting time run", file=sys.stderr, flush=True)
                pid = os.fork()
                if pid == 0:
                    try:
                        os.close(stage_updates)
                        task_cpu.exec_stage(command, tree, environment, descriptors, output.fileno())
                    except BaseException:
                        traceback.print_exc(file=output)
                        output.flush()
                    finally:
                        os._exit(127)
                try:
                    test_status, cpu_s = wait_for_stage(pid, started + timeout_s, timeout_s)
                except task_cpu.MeasurementTimeout as error:
                    print(f"module_cost: {module} time run: {error}", file=sys.stderr, flush=True)
                    return StageTimeout(module, "time", timeout_s)
                wall_s = time.monotonic() - started
                if test_status:
                    _ = output.seek(0)
                    _ = shutil.copyfileobj(output, sys.stderr)
            tests = []
            if report.is_file():
                data = cast(TimeReport, json.loads(report.read_text()))
                tests = [row for row in data["tests"] if row["kind"] == "test"] + data["fixtures"]
        _ = environment.pop("TEST_TIMES_OUT")
        with ((root / "trace.log").open("w+") as output,
              trace_details(install_clock(root, environment, tree)) if box else nullcontext()):
            trace_start = time.monotonic()
            _ = os.write(stage_updates, STAGE_START.pack(trace_start))
            print(f"{module}: starting trace run", file=sys.stderr, flush=True)
            try:
                trace = task_cpu.measure(command, cwd=tree, environment=environment, timeout_s=timeout_s,
                                         pass_fds=descriptors, command_rows=command_rows, output_fd=output.fileno(),
                                         leave_out=is_direct_scope_check)
            except task_cpu.TraceStartFailure as error:
                print(f"{module}: {error}", file=sys.stderr, flush=True)
                trace = task_cpu.TaskCPU([], 0.0, 1, 0, 0)
            except task_cpu.MeasurementTimeout as error:
                print(f"module_cost: {module} trace run: {error}", file=sys.stderr, flush=True)
                return StageTimeout(module, "trace", timeout_s)
            else:
                if trace.status:
                    _ = output.seek(0)
                    _ = shutil.copyfileobj(output, sys.stderr)
    # The time run is not traced; it leaves out the CPU that the trace run measured for the scope checks.
    if trace_only:
        return ModuleCost(module, trace.cpu_s, time.monotonic() - trace_start, trace.status, trace, tests)
    return ModuleCost(module, max(0.0, cpu_s - trace.left_out_cpu_s), wall_s, test_status, trace, tests)


@dataclass(init=False)
class CostArguments(argparse.Namespace):
    tree: Path
    modules: list[str]
    tests: int
    commands: int
    no_bytecode: bool


def stop_worker(descriptor: int) -> None:
    """End the worker so its descendants can reparent to the supervisor."""
    with suppress(ProcessLookupError):
        signal.pidfd_send_signal(descriptor, signal.SIGKILL)


def wait_for_measurement(pid: int, descriptor: int, stage_updates: int, deadline: float, stage_limit: float) -> int:
    """Watch the worker and give each stage time to complete its cleanup."""
    ready = select.poll()
    ready.register(descriptor, select.POLLIN)
    ready.register(stage_updates, select.POLLIN)
    while events := ready.poll(math.ceil(max(0, deadline - time.monotonic()) * 1000)):
        for fd, _ in events:
            if fd == descriptor:
                reaped, status = os.waitpid(pid, os.WNOHANG)
                if reaped:
                    return os.waitstatus_to_exitcode(status)
            else:
                update = os.read(stage_updates, STAGE_START.size)
                if update:
                    stage_started, = cast(tuple[float], STAGE_START.unpack(update))
                    deadline = stage_started + stage_limit
                else:
                    ready.unregister(stage_updates)
    raise TimeoutError


def supervise(request: CostArguments, timeout_s: float, stage_limit: float, stdout: TextIO, stderr: TextIO) -> int:
    """Keep ownership of the worker tree until all descendants exit."""
    _ = adopt_descendants()
    reader, writer = os.pipe()
    try:
        started = time.monotonic()
        pid = os.fork()
        if pid == 0:
            os.close(reader)
            status = 1
            try:
                status = run_measurements(request, timeout_s, writer)
            except BaseException:
                traceback.print_exc()
            finally:
                stdout.flush()
                stderr.flush()
                os._exit(status)
    finally:
        os.close(writer)
    timed_out = False
    try:
        descriptor = os.pidfd_open(pid)
        try:
            status = wait_for_measurement(pid, descriptor, reader, started + stage_limit, stage_limit)
        except TimeoutError:
            timed_out = True
            status = 1
            stop_worker(descriptor)
        finally:
            os.close(descriptor)
    finally:
        os.close(reader)
        pending = dict.fromkeys(task_cpu.stop_pending())
        while task_cpu.reap_exited():
            pending.update(dict.fromkeys(task_cpu.stop_pending()))
    if timed_out:
        error = task_cpu.MeasurementTimeout(timeout_s, (f"{pid} (module_cost measurement)", *pending))
        print(f"module_cost: {error}", file=sys.stderr, flush=True)
    elif pending:
        error = task_cpu.LeftoverProcesses(tuple(pending))
        print(f"module_cost: {error}", file=sys.stderr, flush=True)
        status = 1
    return status if status >= 0 else 128 - status


def reap_supervisor(descriptor: int) -> None:
    """Reap the supervisor when cleanup takes longer than the caller can wait."""
    try:
        with suppress(ChildProcessError):
            _ = os.waitid(os.P_PIDFD, descriptor, os.WEXITED)
    finally:
        os.close(descriptor)


def supervisor_status(pid: int, descriptor: int, deadline: float, timeout_s: float) -> int:
    """Read the supervisor's status within the caller's deadline."""
    ended = select.poll()
    ended.register(descriptor, select.POLLIN)
    if ended.poll(math.ceil(max(0, deadline - time.monotonic()) * 1000)):
        try:
            result = os.waitid(os.P_PIDFD, descriptor, os.WEXITED | os.WNOHANG)
        except ChildProcessError:
            print("module_cost: another reaper collected the supervisor", file=sys.stderr, flush=True)
            return 1
        if result is not None:
            return result.si_status if result.si_code == os.CLD_EXITED else -result.si_status
    raise task_cpu.MeasurementTimeout(timeout_s, (f"{pid} (module_cost supervisor)",))


def wait_for_supervisor(pid: int, descriptor: int, release: int, deadline: float, timeout_s: float) -> int:
    """Give the pidfd to the deferred reaper if the caller's wait ends early."""
    try:
        _ = os.write(release, b"1")
        status = supervisor_status(pid, descriptor, deadline, timeout_s)
    except BaseException:
        threading.Thread(target=reap_supervisor, args=(descriptor,), daemon=True).start()
        raise
    os.close(descriptor)
    return status


def start_supervisor(request: CostArguments, timeout_s: float, stdout: TextIO, stderr: TextIO) -> int:
    """Start the supervisor with an exclusive pidfd acquisition window."""
    stage_limit = timeout_s + 2 * task_cpu.CLEANUP_LIMIT_S
    deadline = time.monotonic() + (1 + 2 * len(request.modules)) * stage_limit + task_cpu.CLEANUP_LIMIT_S
    reader, writer = os.pipe()
    try:
        try:
            pid = os.fork()
            if pid == 0:
                os.close(writer)
                status = 1
                try:
                    released = os.read(reader, 1)
                    os.close(reader)
                    if released == b"1":
                        isolate_child_output(stdout, stderr)
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            try:
                                status = supervise(request, timeout_s, stage_limit, stdout, stderr)
                            except BaseException:
                                traceback.print_exc()
                            finally:
                                stdout.flush()
                                stderr.flush()
                finally:
                    os._exit(status)
        finally:
            os.close(reader)
        # The child waits for release. The caller must let it live until pidfd_open returns.
        descriptor = os.pidfd_open(pid)
        return wait_for_supervisor(pid, descriptor, writer, deadline, timeout_s)
    finally:
        os.close(writer)


def isolate_child_output(stdout: TextIO, stderr: TextIO) -> None:
    """Replace both standard descriptors and close inherited output pipe aliases."""
    streams = (sys.stdout, sys.stderr)
    descriptors = {1, 2}
    for stream in streams:
        with suppress(io.UnsupportedOperation):
            descriptors.add(stream.fileno())
    pipes: set[tuple[int, int]] = set()
    for descriptor in descriptors:
        with suppress(OSError):
            info = os.fstat(descriptor)
            if stat.S_ISFIFO(info.st_mode) or stat.S_ISSOCK(info.st_mode):
                pipes.add((info.st_dev, info.st_ino))
    _ = os.dup2(stdout.fileno(), 1)
    _ = os.dup2(stderr.fileno(), 2)
    if pipes:
        for entry in os.listdir("/proc/self/fd"):
            descriptor = int(entry)
            with suppress(OSError):
                info = os.fstat(descriptor)
                if (info.st_dev, info.st_ino) in pipes:
                    os.close(descriptor)


def main(argv: list[str] | None = None) -> int:
    """Run main in its own CLI process.

    A caller that stops the child, reaps its children, or stops reading its output is out of contract.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--tree", type=Path, required=True)
    _ = parser.add_argument("--tests", type=int, default=0, metavar="N")
    _ = parser.add_argument("--commands", type=int, default=0, metavar="N")
    _ = parser.add_argument("--no-bytecode", action="store_true",
                            help="compile no tree first, so each process compiles each import that has no bytecode in the tree, "
                            + "as the gate did before 2026-11-28")
    _ = parser.add_argument("modules", nargs="+", metavar="folder/file")
    request = parser.parse_args(argv, namespace=CostArguments())
    if sys.platform != "linux":
        print("module_cost: process and exec measurements require Linux", file=sys.stderr, flush=True)
        return 1
    try:
        timeout_s = task_cpu.measurement_timeout_s()
        replay_limit = conf.read("test_times").whole("module_cost.max_output_replay_bytes")
    except conf.Unusable as error:
        print(f"module_cost: {error}", file=sys.stderr, flush=True)
        return 1
    timeout_message = ""
    with child_output(sys.stdout, replay_limit) as stdout, child_output(sys.stderr, replay_limit) as stderr:
        try:
            status = start_supervisor(request, timeout_s, stdout, stderr)
        except task_cpu.MeasurementTimeout as error:
            timeout_message = str(error)
            status = 1
    if timeout_message:
        print(f"module_cost: {timeout_message}", file=sys.stderr, flush=True)
    return status if status >= 0 else 128 - status


@contextmanager
def child_output(stream: TextIO, replay_limit: int) -> Generator[TextIO]:
    """Copy a limited snapshot and preserve the child's write offset."""
    stream.flush()
    with TemporaryFile(mode="w+", encoding="utf-8", errors="backslashreplace") as output:
        yield output
        descriptor = output.fileno()
        size = os.fstat(descriptor).st_size
        limit = min(size, replay_limit)
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        offset = 0
        ends_with_newline = True
        while offset < limit:
            data = os.pread(descriptor, min(limit - offset, 65536), offset)
            if not data:
                break
            offset += len(data)
            ends_with_newline = data.endswith(b"\n")
            _ = stream.write(decoder.decode(data))
        _ = stream.write(decoder.decode(b"", final=True))
        if size > limit:
            start = "" if ends_with_newline else "\n"
            print(f"{start}module_cost: output truncated after {limit} bytes", file=stream)
        stream.flush()


def run_measurements(request: CostArguments, timeout_s: float, stage_updates: int) -> int:
    """Reap stage orphans for CPU accounting while the worker is alive."""
    _ = adopt_descendants()
    try:
        tree = request.tree.resolve()
        with (measurement_place(tree, tree) if box is None else nullcontext(None)) as place:
            try:
                status = report_costs(request, timeout_s, stage_updates, place)
                if place is not None:
                    place.status = status
                return status
            finally:
                if task_cpu.reap_exited():
                    _ = task_cpu.stop_pending()
    except MeasurementBlocked as error:
        print(f"module_cost: BLOCKED: {error}", file=sys.stderr, flush=True)
        return 1
    except (conf.Unusable, task_cpu.MeasurementTimeout, task_cpu.LeftoverProcesses) as error:
        print(f"module_cost: {error}", file=sys.stderr, flush=True)
        return 1


def report_costs(request: CostArguments, timeout_s: float, stage_updates: int, place: QueuePlace | None) -> int:
    tree = request.tree.resolve()
    # As in a gate: compile the tree once in place; the test processes read this bytecode and write none.
    if not request.no_bytecode:
        compile_bytecode(tree)
    results: list[ModuleCost | StageTimeout] = []
    for module in request.modules:
        result = measure(tree, module, timeout_s, stage_updates, place, command_rows=bool(request.commands),
                         trace_only=box is not None and not request.tests)
        results.append(result)
        # Each row is written when its module ends, so a later stop of the worker keeps the rows before it.
        print(f"{module}: ended: " + ", ".join(result.row()[1:]), file=sys.stderr, flush=True)
    costs = [result for result in results if isinstance(result, ModuleCost)]
    passed = all(result.passed for result in results)
    total = ["total", seconds(sum(cost.cpu_s for cost in costs)),
             str(sum(cost.trace.processes for cost in costs)), str(sum(cost.trace.execs for cost in costs)),
             seconds(sum(cost.wall_s for cost in costs)), "PASS" if passed else "RED"]
    print_table(["module", "CPU s", "processes", "execs", "wall s", "test status"],
                [*[result.row() for result in results], total])
    if timeouts := len(results) - len(costs):
        print(f"The total leaves out the modules that passed the stage limit: {timeouts}.")
    print("Counts include the module_run supervisor: one extra process and no extra exec.")
    if left_out := sum(cost.trace.left_out for cost in costs):
        print(f"Counts leave out {left_out} direct test scope checks (busctl get-property), which a gate does not run: "
              + f"{seconds(sum(cost.trace.left_out_cpu_s for cost in costs))} CPU s.")
    if request.tests:
        if box:
            for cost in costs:
                print("L643TIME", cost.module, cost.cpu_s, cost.wall_s)
                tests = [test for test in cost.tests if test["kind"] == "test"]
                for test in sorted(tests, key=lambda entry: -entry["cpu_s"])[:request.tests]:
                    print("L643TEST", cost.module, json.dumps(test))
        rows = [[cost.module, row["test"], row["kind"], seconds(row["cpu_s"]), seconds(row["s"])]
                for cost in costs
                for row in sorted(cost.tests, key=lambda row: (-row["cpu_s"], row["test"]))[:request.tests]]
        print_table(["module", "test or fixture", "kind", "CPU s", "wall s"], rows)
    if request.commands:
        for cost in costs:
            tasks = cost.trace
            print("Trace CPU", tasks.cpu_s)
            print_table([cost.module + " command", "starts", "CPU s"],
                        [[row.command, str(row.starts), seconds(row.cpu_s)]
                         for row in tasks.commands[:request.commands]])
            print(f"unassigned {tasks.cpu_s - sum(row.cpu_s for row in tasks.commands):+.6f} CPU s")
    return int(not passed)


box: GateBoxParent | None = None


def box_cost() -> None:
    """Use the parent folder and the reservation of the AWS gate."""
    global box
    box = GateBoxParent(Path(sys.argv.pop(1)))
    deadline = float(sys.argv.pop(3))
    _ = adopt_descendants()

    def cut(_number: int, _frame: object) -> None:
        raise SystemExit(124)

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise SystemExit(124)
    _ = signal.signal(signal.SIGALRM, cut)
    _ = signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        parent = gate_suite_parent(Path.cwd(), box)
        with build_folders.use_gate_publication_root(parent), build_folders.use_box_publication_home(Path.home()):
            raise SystemExit(main())
    finally:
        _ = signal.setitimer(signal.ITIMER_REAL, 0)
        _ = task_cpu.stop_pending()


# Measure only outer import calls on each thread. Count the module bodies once.
IMPORT_TIMER = r"""
def _l3165_install():
    import _thread, atexit, os, sys, time
    if hasattr(sys, "_l3165_imports"):
        return
    sys._l3165_imports = 0
    bootstrap = sys.modules["_frozen_importlib"]
    original = bootstrap._find_and_load
    active = set()
    pid = os.getpid()
    saved = 0
    external = sys.modules["_frozen_importlib_external"]
    compile_source = external.SourceLoader.source_to_code
    read_code = external._compile_bytecode
    library = getattr(sys, "_stdlib_dir", "") or os.path.dirname(os.__file__)
    tag = sys.implementation.cache_tag
    hits = {}
    files = {}
    compiling = {}
    lock = _thread.allocate_lock()
    clock = time.thread_time_ns

    def fork():
        nonlocal pid, saved, lock
        pid = os.getpid()
        saved = sys._l3165_imports = 0
        active.clear()
        compiling.clear()
        files.clear()
        hits.clear()
        lock = _thread.allocate_lock()
    os.register_at_fork(after_in_child=fork)

    def classify(path):
        path = os.path.abspath(path)
        if path.startswith(FIXTURE_ROOT):
            return "fixture", path[len(FIXTURE_ROOT):]
        if path.startswith(CHECKOUT_ROOT):
            return "checkout", path[len(CHECKOUT_ROOT):]
        if path.startswith(library + "/") or "/site-packages/" in path or "/dist-packages/" in path:
            return "library", path
        return "other", path

    def reason(path, data):
        try:
            expected = external.cache_from_source(path)
            try:
                with open(expected, "rb") as stream:
                    header = stream.read(16)
            except FileNotFoundError:
                folder, filename = os.path.split(expected)
                prefix = filename.split("." + tag)[0] + "."
                for entry in os.listdir(folder):
                    if entry.startswith(prefix) and entry.endswith(".pyc") and entry[len(prefix):-4].split(".")[0] != tag:
                        return "other tag"
                return "no file"
            if header[:4] != external.MAGIC_NUMBER:
                return "bad magic"
            if len(header) == 16 and header[4] & 1:
                import _imp
                if header[8:] != _imp.source_hash(external._RAW_MAGIC_NUMBER, data):
                    return "hash changed"
            return "other invalidation"
        except FileNotFoundError:
            return "no file"
        except (OSError, ValueError, TypeError, NotImplementedError):
            return "unknown"

    def source(self, data, path, *, _optimize=-1):
        key = _thread.get_ident()
        stack = compiling.setdefault(key, [])
        stack.append(0)
        start = clock()
        try:
            return compile_source(self, data, path, _optimize=_optimize)
        finally:
            elapsed = clock() - start
            if stack:
                exclusive = elapsed - stack.pop()
                if stack:
                    stack[-1] += elapsed
                kind, name = classify(path)
                why = reason(path, data) if kind == "checkout" else ""
                with lock:
                    row = files.setdefault((kind, name, why), [0, 0])
                    row[0] += 1
                    row[1] += exclusive

    def bytecode(data, name=None, bytecode_path=None, source_path=None):
        result = read_code(data, name, bytecode_path, source_path)
        if source_path:
            kind, _ = classify(source_path)
            with lock:
                hits[kind] = hits.get(kind, 0) + 1
        return result

    def save():
        nonlocal saved
        with lock:
            saved = sys._l3165_imports
            try:
                # Append one delta. A later checkpoint never repeats a compile or hit.
                line = "import %d %d %s %a\n" % (pid, saved, tag, (hits, files))
                with open(LOG_PATH, "ab", buffering=0) as output:
                    output.write(line.encode("ascii"))
                hits.clear()
                files.clear()
            except OSError:
                pass

    external.SourceLoader.source_to_code = source
    external._compile_bytecode = bytecode
    def load(name, import_):
        key = _thread.get_ident()
        if key in active:
            return original(name, import_)
        active.add(key)
        start = time.thread_time_ns()
        try:
            return original(name, import_)
        finally:
            sys._l3165_imports += time.thread_time_ns() - start
            active.discard(key)
            if sys._l3165_imports - saved > 5000000:
                save()
    bootstrap._find_and_load = load
    def finish():
        if pid == os.getpid():
            save()
    atexit.register(finish)
    sys._l3165_finish = finish
_l3165_install()
"""

# The fixture filters PYTHONPATH. Give its temporary copies the same clock as the trace runner.
RUNNER_TIMER = r"""
def _l3165_fixture():
    import os, sys
    if not sys.argv[0].endswith("module_run.py"):
        return
    from scripts.lib import helper_tree_test_support as helpers
    import subprocess
    from pathlib import Path
    hook = os.path.dirname(__file__)
    launch = subprocess.Popen.__init__
    from functools import wraps
    @wraps(launch)
    def observed(self, *args, **kwargs):
        env = kwargs.get("env")
        if env is not None and all(isinstance(key, str) for key in env):
            path = env.get("PYTHONPATH", "")
            if isinstance(path, str) and hook not in path.split(os.pathsep):
                kwargs["env"] = dict(env, PYTHONPATH=path + os.pathsep + hook if path else hook)
        launch(self, *args, **kwargs)
    subprocess.Popen.__init__ = observed
    if "test_real_aws_cli.py" in sys.argv:
        write = Path.write_text
        def timed_driver(path, text, *args, **kwargs):
            if path.name == "cli_driver.py" and path.resolve().is_relative_to(ROOT_PATH):
                text = TIMER_CODE + text.replace("        os._exit(0)", "        sys._l3165_finish()\n        os._exit(0)")
            return write(path, text, *args, **kwargs)
        Path.write_text = timed_driver
    copy = helpers.copy_helpers
    def measured(home, *folders):
        scripts = copy(home, *folders)
        if not scripts.resolve().is_relative_to(ROOT_PATH):
            return scripts
        startup = scripts / "lib/python_startup/sitecustomize.py"
        if not startup.is_file() or not startup.resolve().is_relative_to(ROOT_PATH):
            return scripts
        marker = "from __future__ import annotations"
        text = startup.read_text()
        startup.write_text(text.replace(marker, marker + "\n" + TIMER_CODE, 1))
        return scripts
    helpers.copy_helpers = measured
_l3165_fixture()
"""

def install_clock(root: Path, environment: dict[str, str], tree: Path) -> Path:
    log = root / "imports.log"
    log.touch()
    hook = root / "clock"
    hook.mkdir()
    timer = (IMPORT_TIMER.replace("LOG_PATH", repr(str(log)))
             .replace("FIXTURE_ROOT", repr(str(root.resolve()) + "/"))
             .replace("CHECKOUT_ROOT", repr(str(tree.resolve()) + "/")))
    code = RUNNER_TIMER.replace("ROOT_PATH", repr(str(root.resolve()))).replace(
        "TIMER_CODE", repr(timer))
    _ = (hook / "sitecustomize.py").write_text(timer + code)
    environment["PYTHONPATH"] += os.pathsep + str(hook)
    return log


original_command_name = task_cpu.command_name

def short_command(arguments: Sequence[str]) -> str:
    if Path(arguments[0]).name.startswith(("python", "pypy")) and "-c" in arguments:
        i = arguments.index("-c")
        if len(arguments) > i + 2 and arguments[i+2].endswith("process_supervisor.py"):
            return "python process_supervisor.py"
        if len(arguments) > i + 4 and "_shim_python_startup" in arguments[i+1] and arguments[i+3] == "file":
            return "python " + Path(arguments[i+4]).name
    name = original_command_name(arguments)
    program, _, script = name.partition(" ")
    if program.startswith(("python", "pypy")):
        program = "python"
    return (program + " " + Path(script).name).strip() if script else program


type ClockDelta = tuple[dict[str, int], dict[tuple[str, str, str], list[int]]]


@contextmanager
def trace_details(log: Path) -> Generator[None]:
    """Use the same task stops as task_cpu. Keep each stage before the tracer combines its samples."""
    read_clock = task_cpu.schedstat_cpu_s
    stages: list[tuple[int, str, float, bool, bool]] = []

    def clock(pid: int) -> float:
        cpu = read_clock(pid)
        frame = currentframe()
        if frame is None or frame.f_back is None:
            return cpu
        state = cast(dict[str, object], frame.f_back.f_locals)
        del frame
        names = cast(dict[int, str], state["commands"])
        starts = cast(dict[int, float], state["stage_starts"])
        if pid not in cast(set[int], state["left_out"]):
            event = cast(int, state["event"])
            if event != 4 or not state["leaves"]:
                leader = pid in cast(set[int], state["leaders"])
                started = leader and (event == 6 or pid in cast(set[int], state["exec_stages"]))
                stages.append((pid, names[pid], cpu - starts.get(pid, 0.0), started, event == 6))
        return cpu

    name = task_cpu.command_name
    task_cpu.schedstat_cpu_s = clock
    task_cpu.command_name = short_command
    try:
        yield
    finally:
        task_cpu.schedstat_cpu_s = read_clock
        task_cpu.command_name = name
    imports: dict[int, float] = {}
    totals = CompileTotals()
    programs = {pid: program for pid, program, _, started, final in stages if started and final}
    samples: dict[int, dict[str, int]] = {}
    with log.open() as records:
        for line in records:
            fields = line.split(maxsplit=4)
            if len(fields) != 5 or fields[0] != "import":
                continue
            pid, elapsed, tag = int(fields[1]), int(fields[2]), fields[3]
            try:
                hits, files = cast(ClockDelta, ast.literal_eval(fields[4]))
            except (SyntaxError, ValueError):
                continue
            if pid not in imports:
                totals.tags[tag] = totals.tags.get(tag, 0) + 1
            imports[pid] = elapsed / 1e9
            program = programs.get(pid, "[unmatched]")
            sample = samples.setdefault(pid, {})
            for kind, count in hits.items():
                sample[kind + "Hits"] = sample.get(kind + "Hits", 0) + count
                totals.hits[kind] = totals.hits.get(kind, 0) + count
            for (kind, path, reason), (count, ns) in files.items():
                totals.add(kind, path, program, reason, count, ns)
                sample[kind] = sample.get(kind, 0) + count
    if samples:
        pid = max(samples, key=lambda key: (samples[key].get("fixture", 0), samples[key].get("checkoutHits", 0)))
        print("L643COMPILE SAMPLE", pid, programs.get(pid, "[unmatched]"), json.dumps(samples[pid]))
    split = [0.0] * 6
    commands: dict[str, float] = {}
    starts: dict[str, int] = {}
    import_cost: dict[str, float] = {}
    missed = 0
    missing_cpu = 0.0
    for pid, program, cpu, started, final in stages:
        executable = program.split(" ", 1)[0]
        commands[program] = commands.get(program, 0.0) + cpu
        starts[program] = starts.get(program, 0) + int(started)
        column = 5 if program == "python module_run.py" else {"python": 1, "git": 2, "bash": 3}.get(executable, 4)
        if started and executable == "python":
            if not final or pid not in imports:
                missed += 1
                missing_cpu += cpu
            else:
                elapsed = min(cpu, imports[pid])
                import_cost[program] = import_cost.get(program, 0.0) + elapsed
                split[0] += elapsed
                cpu -= elapsed
        split[column] += cpu
    totals.missing = missed
    totals.missing_cpu = missing_cpu
    totals.trace_cpu = sum(split)
    print("COMPILED", json.dumps(asdict(totals), separators=(",", ":")), flush=True)
    rows = [[key, starts[key], cpu, import_cost.get(key, 0.0)] for key, cpu in commands.items()]
    print("SPLIT", *(f"{value:.9f}" for value in split), missed, missing_cpu, "|",
          json.dumps(rows, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
