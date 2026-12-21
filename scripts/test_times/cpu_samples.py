"""Sample the test process during the AWS timing pass."""
import atexit
from collections import Counter
from functools import cache
import json
from os import environ, getpid, times
from pathlib import Path
import re
import signal
import sys
from types import FrameType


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


def sample(module: str, report: Path, *, shared: bool = True) -> None:
    owner = getpid()
    start = times()
    total = 0
    leaf: Counter[str] = Counter()
    inclusive: Counter[str] = Counter()
    scripts: Counter[str] = Counter()
    tests: Counter[str] = Counter()

    def tick(_number: int, frame: FrameType | None) -> None:
        nonlocal total
        if frame is None or getpid() != owner:
            return
        total += 1
        seen: set[str] = set()
        need_script = True
        need_test = not shared
        while frame is not None:
            code = frame.f_code
            path = source_name(code.co_filename) if shared else code.co_filename
            name = code.co_qualname
            line = f"{path}:{frame.f_lineno} {name}"
            if not seen:
                leaf[line] += 1
            seen.add(f"{path} {name}")
            if need_script and (path.startswith("scripts/") or "/scripts/" in path):
                scripts[line] += 1
                need_script = False
            if need_test and code.co_name.startswith(("test_", "setUp")):
                tests[line] += 1
                need_test = False
            frame = frame.f_back
        inclusive.update(seen)

    def finish() -> None:
        if getpid() != owner:
            return
        _ = signal.setitimer(signal.ITIMER_PROF, 0)
        end = times()
        own = end.user + end.system - start.user - start.system
        children = end.children_user + end.children_system - start.children_user - start.children_system
        with report.open("w") as out:
            if shared:
                json.dump({"module": module, "self_s": round(own, 6), "children_s": round(children, 6),
                           "samples": total, "counts": {"self": leaf, "inclusive": inclusive, "scripts": scripts}}, out)
                return
            print("L643SAMPLECPU", module, f"{own:.6f}", f"{children:.6f}", file=out)
            print("L643SAMPLETOTAL", module, total, file=out)
            for kind, counts, limit in (("self", leaf, 40), ("inclusive", inclusive, 80),
                                        ("scripts", scripts, 60), ("test", tests, 40)):
                for name, count in counts.most_common(limit):
                    print("L643SAMPLE", module, kind, count, f"{100 * count / total:.2f}", name, file=out)

    _ = atexit.register(finish)
    _ = signal.signal(signal.SIGPROF, tick)
    _ = signal.setitimer(signal.ITIMER_PROF, 0.005, 0.005)


def arm(module: str, report: Path, *, shared: bool = True) -> None:
    """Wait for module_run.py to fork the test process. Stop the call hook before discovery."""
    def enter(frame: FrameType, event: str, _arg: object) -> None:
        if event == "call" and frame.f_code.co_name == "run_module" and frame.f_code.co_filename == sys.argv[0]:
            sys.setprofile(None)
            sample(module, report, shared=shared)

    sys.setprofile(enter)
