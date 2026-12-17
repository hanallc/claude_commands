"""Record the CPU time of each compile that sccache runs for a build (List 661).

sccache runs each compile in its server: on natedev outside the step's cgroup, on the Mac outside cargo's process
tree. The sccache_cpu wrapper sends each compile through a copy of this program. It runs rustc, waits for it, and
adds the CPU time of rustc and its children to the record of the build that asked for the compile.

This file uses only the standard library: it runs inside the sccache server, outside the repository environment.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import FrameType
from typing import cast

# Both under the home folder. cargo reads WRAPPER relative to the home folder, the parent of ~/.cargo.
RECORDS_FOLDER = ".local/state/rustc-cpu/records"
WRAPPER = ".claude/scripts/build_queue/sccache_cpu"
STEP_SCOPE_ENV = "BUILDLOG_STEP_SCOPE"
# sccache_cpu sets these: the pid of cargo, and its own pid, which becomes the sccache client.
CARGO_ENV = "RUSTC_CPU_CARGO"
CLIENT_ENV = "RUSTC_CPU_CLIENT"
FORWARDED_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# A build runs for hours at most; its record is gone two days after its last compile.
RECORD_DAYS = 2


def scope_record_name(scope: Path) -> str:
    return "scope-" + scope.name


def cargo_record_name(pid: int) -> str:
    return f"cargo-{pid}"


def record_name(environment: Mapping[str, str]) -> str | None:
    """A queued natedev step names its scope; any other build is named by its cargo pid."""
    scope = environment.get(STEP_SCOPE_ENV, "")
    if scope:
        return scope_record_name(Path(scope))
    cargo = environment.get(CARGO_ENV, "")
    return cargo_record_name(int(cargo)) if cargo.isdecimal() else None


def prune(folder: Path, now: float) -> None:
    """Delete the records that no compile changed for RECORD_DAYS. Each step scope name holds a systemd invocation
    number, so no later step reuses it; the Mac reading deletes the record of a cargo pid that ended."""
    try:
        records = list(folder.glob("*.cpu"))
    except OSError:
        return
    for record in records:
        try:
            if now - record.stat().st_mtime > RECORD_DAYS * 86_400:
                record.unlink()
        except OSError:
            continue


def records_folder(home: Path) -> Path:
    return home / RECORDS_FOLDER


def recorded_seconds(folder: Path, name: str) -> float:
    """The CPU seconds of the ended compiles that the record names; zero when there is no record."""
    try:
        text = (folder / f"{name}.cpu").read_text()
    except OSError:
        return 0.0
    total = 0.0
    for line in text.splitlines():
        try:
            total += float(line)
        except ValueError:
            # A line that a full disk cut short adds nothing.
            continue
    return total


def wrapper_active(home: Path) -> bool:
    """cargo sends compiles through sccache_cpu; until then a CPU total leaves out the sccache compiles."""
    import tomllib

    try:
        config: Mapping[str, object] = tomllib.loads((home / ".cargo/config.toml").read_text())
    except (OSError, ValueError):
        return False
    build = config.get("build")
    return isinstance(build, dict) and cast(Mapping[str, object], build).get("rustc-wrapper") == WRAPPER


def runs_in_server(environment: Mapping[str, str], parent: int) -> bool:
    """With no server, the sccache client runs the compile itself, inside the build, which counts it already."""
    client = environment.get(CLIENT_ENV, "")
    return not (client.isdecimal() and int(client) == parent)


def add_record(folder: Path, name: str, seconds: float, now: float) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / f"{name}.cpu").exists():
            # Only the first compile of a build looks for old records.
            prune(folder, now)
        # One short append per compile: concurrent compiles of one build never mix their lines.
        with (folder / f"{name}.cpu").open("a") as record:
            _ = record.write(f"{seconds:.6f}\n")
    except OSError:
        # A record that cannot be written must not fail the compile.
        pass


def run(argv: Sequence[str], environment: Mapping[str, str], home: Path) -> int:
    """Run `rustc_cpu.py <rustc> <arguments>` and return the exit code of rustc."""
    compiler = subprocess.Popen([argv[1], *argv[2:]])

    def forward(signal_number: int, _frame: FrameType | None) -> None:
        compiler.send_signal(signal_number)

    for signal_number in FORWARDED_SIGNALS:
        _ = signal.signal(signal_number, forward)
    _, status, usage = os.wait4(compiler.pid, 0)
    code = os.waitstatus_to_exitcode(status)
    # wait4 reaped the compiler: tell Popen, so it does not wait for it again.
    compiler.returncode = code
    name = record_name(environment)
    if name is not None and runs_in_server(environment, os.getppid()):
        add_record(records_folder(home), name, usage.ru_utime + usage.ru_stime, time.time())
    return 128 - code if code < 0 else code


if __name__ == "__main__":
    sys.exit(run(sys.argv, os.environ, Path.home()))
