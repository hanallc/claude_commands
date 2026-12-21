"""Sample the test process and its pool workers during the AWS timing pass."""
import atexit
from collections import Counter
from collections.abc import Callable
from functools import cache, partial
import json
from os import environ, getpid, times
from pathlib import Path
import re
import signal
import sys
from types import FrameType
from typing import cast


TEMP_ROOT = environ.get("TMPDIR", "/tmp").rstrip("/") + "/"


@cache
def source_name(path: str) -> str:
    if "/scripts/" in path:
        return "scripts/" + path.rsplit("/scripts/", 1)[1]
    if path.startswith("/nix/store/"):
        return re.sub(r"^/nix/store/[a-z0-9]{32}-", "/nix/store/", path)
    if path.startswith((TEMP_ROOT, "/tmp/", "/var/tmp/", "/dev/shm/")) or "/test-runs/" in path:
        return "<tmp>/" + path.rsplit("/", 1)[-1]
    return path


CAUSES = ("import", "wait", "git_fixture", "child_process", "code_under_test", "test_code", "harness", "other")
LAST_STACK_RULE = CAUSES.index("child_process")
OTHER = CAUSES.index("other")


@cache
def frame_priority(path: str, qualname: str) -> int:
    """Use the short function name for the four rules that apply to the whole stack."""
    file = path.rsplit("/", 1)[-1]
    name = qualname.rsplit(".", 1)[-1].lower()
    if path.startswith("<frozen importlib._bootstrap") or "/importlib/" in path or path.startswith("importlib/"):
        return CAUSES.index("import")
    if (any(word in name for word in ("wait", "poll", "until", "sleep"))
            or file == "selectors.py" or (file == "queue.py" and name == "get")):
        return CAUSES.index("wait")
    test = (file.startswith("test_") or file.endswith(("_test.py", "_tests.py", "tests.py"))
            or any(word in file for word in ("test_support", "fixture", "conftest")))
    if test and any(word in name for word in ("git", "repo", "commit", "clone", "worktree")):
        return CAUSES.index("git_fixture")
    if file == "subprocess.py" or ("/multiprocessing/" in path and (file, name) in {
            ("popen_fork.py", "_launch"), ("forkserver.py", "main"), ("util.py", "spawnv_passfds")}):
        return CAUSES.index("child_process")
    if not path.startswith("scripts/"):
        return OTHER
    if path == "scripts/lib/session_python_startup/sitecustomize.py" and qualname.startswith("_unittest_boundary.<locals>."):
        return OTHER
    if path.startswith(("scripts/test_times/", "scripts/lib/session_python_startup/")):
        return CAUSES.index("harness")
    return CAUSES.index("test_code" if test else "code_under_test")


def sample(module: str, report: Path) -> Callable[[], None]:
    owner = getpid()
    start = times()
    total = 0
    cause: Counter[str] = Counter()
    leaf: Counter[str] = Counter()
    inclusive: Counter[str] = Counter()
    scripts: Counter[str] = Counter()

    def tick(_number: int, frame: FrameType | None) -> None:
        nonlocal total
        if frame is None or getpid() != owner:
            return
        total += 1
        seen: set[str] = set()
        priority = OTHER
        need_script = True
        while frame is not None:
            code = frame.f_code
            if code is run_worker.__code__:
                break
            path = source_name(code.co_filename)
            name = code.co_qualname
            if priority:
                candidate = frame_priority(path, name)
                # Only a whole-stack rule can replace the newest scripts frame.
                if priority == OTHER or candidate <= LAST_STACK_RULE:
                    priority = min(priority, candidate)
            line = f"{path}:{frame.f_lineno} {name}"
            if not seen:
                leaf[line] += 1
            seen.add(f"{path} {name}")
            if need_script and (path.startswith("scripts/") or "/scripts/" in path):
                scripts[line] += 1
                need_script = False
            frame = frame.f_back
        cause[CAUSES[priority]] += 1
        inclusive.update(seen)

    def finish() -> None:
        if getpid() != owner:
            return
        _ = signal.setitimer(signal.ITIMER_PROF, 0)
        end = times()
        own = end.user + end.system - start.user - start.system
        children = end.children_user + end.children_system - start.children_user - start.children_system
        with report.open("w") as out:
            json.dump({"module": module, "self_s": round(own, 6), "children_s": round(children, 6),
                       "samples": total, "counts": {"self": leaf, "inclusive": inclusive, "scripts": scripts, "cause": cause}}, out)

    _ = signal.signal(signal.SIGPROF, tick)
    _ = signal.setitimer(signal.ITIMER_PROF, 0.005, 0.005)
    return finish


def run_worker(module: str, report: Path, target: Callable[..., object], /,
               *args: object, **kwargs: object) -> object:
    # Some pool workers use os._exit and skip the normal exit hooks.
    finish = sample(module, report.with_suffix(f".worker-{getpid()}.json"))
    try:
        return target(*args, **kwargs)
    finally:
        finish()


def profile_pools(module: str, report: Path) -> None:
    """Wrap the pool target before multiprocessing transfers it to the worker."""
    from multiprocessing.process import BaseProcess

    start = BaseProcess.start

    def launch(process: BaseProcess) -> None:
        target = cast(Callable[..., object] | None, getattr(process, "_target", None))
        if target is not None and (getattr(target, "__module__", ""), getattr(target, "__name__", "")) in {
                ("concurrent.futures.process", "_process_worker"), ("multiprocessing.pool", "worker")}:
            setattr(process, "_target", partial(run_worker, module, report, target))
        start(process)

    setattr(BaseProcess, "start", launch)


def arm(module: str, report: Path) -> None:
    """Wait for module_run.py to fork the test process. Stop the call hook before discovery."""
    def enter(frame: FrameType, event: str, _arg: object) -> None:
        if event == "call" and frame.f_code.co_name == "run_module" and frame.f_code.co_filename == sys.argv[0]:
            sys.setprofile(None)
            # Workers that start a new interpreter must import the target by its package name.
            from scripts.test_times import cpu_samples
            cpu_samples.profile_pools(module, report)
            _ = atexit.register(sample(module, report))

    sys.setprofile(enter)
