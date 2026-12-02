"""Run the short worker processes that mac_queue_run starts: the caller watch and the Mac smoke steps.

Each worker starts as `mac_queue_run.py <action>`, so a natedev and a Mac of different versions keep one
command line. This module loads only what the workers need, not the queue client.
"""
from __future__ import annotations

import contextlib
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from scripts.lib import conf, process_group
from scripts.lib.atomic_file import write_text_atomic

# The first word of a worker command line, and the number of words after it.
ACTIONS = {"watch-caller": 2, "smoke-work": 2, "smoke-status": 1}
SMOKE_COPY = "smoke-copy"


def smoke_status_path(episode: str) -> Path:
    """Name the status file inside this run's Mac scratch folder."""
    from scripts.lib import copy_record

    if uuid.UUID(hex=episode).hex != episode:
        raise ValueError("the Mac smoke run has an invalid episode")
    return copy_record.root() / f"mac-smoke-{episode}" / "status"


def take_smoke_status(episode: str) -> int:
    """Return the status and remove its scratch folder."""
    path = smoke_status_path(episode)
    try:
        status = path.read_bytes()
    except FileNotFoundError:
        return 1
    shutil.rmtree(path.parent)
    _ = sys.stdout.buffer.write(b"mac_smoke_status=" + status)
    return 0


def run_smoke_copy(command: list[str]) -> int:
    """Publish the copy command's exit code after the lease closes."""
    from scripts.lib import scratch

    episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
    status_file = smoke_status_path(episode)
    status_file.unlink(missing_ok=True)
    result = subprocess.run(command)
    status = result.returncode if result.returncode >= 0 else 128 - result.returncode
    status_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = time.time()
    # The hourly sweep lists an orphaned status folder for manual removal after it expires.
    scratch.write_record(status_file.parent, scratch.task_or_default("", now), now, throwaway=True)
    write_text_atomic(status_file, f"{status}\n", new_file_mode=0o600)
    return 0


def run_smoke_work(work: str, cleanup: str) -> int:
    """Stop the smoke work on SSH EOF and settle the copy before its lease ends."""
    from scripts.lib.build_folders import COPY_KEEP_ENV

    episode = os.environ["MAC_PLACEMENT"].partition("/")[0]
    home = Path.home()
    incoming = sys.stdin.fileno()
    if select.select([incoming], [], [], 0)[0]:
        return 1
    environment = dict(os.environ)
    checkout = Path.cwd()
    keep_file = Path(os.environ[COPY_KEEP_ENV])
    _ = keep_file.write_text("Mac smoke checkout clearance is unconfirmed.\n")
    descriptor, token = tempfile.mkstemp(prefix=".mac-smoke-launch-", dir=checkout)
    os.close(descriptor)
    environment["MAC_SMOKE_LAUNCH_TOKEN"] = token
    os.chdir(home)
    locks = tuple(int(number) for number in os.environ.get("COPIES_COMMAND_LEASE_FDS", "").split(",") if number)
    group = subprocess.Popen(["/bin/zsh", "-c", work], cwd=checkout, start_new_session=True,
                             env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, pass_fds=locks)
    assert group.stdout is not None
    output = group.stdout.fileno()
    disconnected = False
    try:
        while True:
            ready, _, _ = select.select([incoming, output], [], [])
            if incoming in ready:
                disconnected = True
                break
            chunk = os.read(output, 65536)
            if not chunk:
                _ = group.wait()
                break
            _ = sys.stdout.buffer.write(chunk)
            _ = sys.stdout.buffer.flush()
    finally:
        if group.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process_group.send_process_group(group.pid, signal.SIGKILL)
            _ = group.wait()
        _ = group.stdout.close()
        cleared = subprocess.run(["/bin/zsh", "-c", cleanup, "cleanup-copy", str(checkout)], cwd=home,
                                 env=environment, stdin=subprocess.DEVNULL)
    if disconnected:
        return 1
    status = group.wait()
    if status < 0:
        status = 128 - status
    status = status or (cleared.returncode if cleared.returncode >= 0 else 128 - cleared.returncode)
    release_timeout = conf.read("production").whole("mac_run_status_grace_seconds")
    print(f"\nmac_smoke_ready={episode}", flush=True)
    if not select.select([incoming], [], [], release_timeout)[0]:
        print(f"mac queue: the copy release timed out after {release_timeout}s", file=sys.stderr)
        return status or 1
    return status if os.read(incoming, 1) == b"\n" else status or 1


CALLER_EXITED = 3


def watch_caller(caller: int, queue: int) -> int:
    """Report readiness and wait for a caller or queue exit."""
    watch = select.poll()
    try:
        watch.register(queue, select.POLLIN)
        watch.register(caller, select.POLLIN)
        if watch.poll(0):
            return 2
        print("ready", flush=True)
        events = dict(watch.poll())
        if queue in events:
            return 0
        if events.get(caller, 0) & (select.POLLIN | select.POLLHUP):
            return CALLER_EXITED
    except OSError as error:
        print(f"mac queue: caller watch failed: {error}", file=sys.stderr)
    return 2


def is_worker(words: list[str]) -> bool:
    """Tell if a command line names a worker action with its words."""
    if not words:
        return False
    if words[0] == SMOKE_COPY:
        return len(words) > 1
    return ACTIONS.get(words[0]) == len(words) - 1


def main(words: list[str]) -> int:
    """Run the worker action that `is_worker` accepted."""
    action, arguments = words[0], words[1:]
    if action == "watch-caller":
        return watch_caller(int(arguments[0]), int(arguments[1]))
    if action == "smoke-work":
        return run_smoke_work(arguments[0], arguments[1])
    if action == SMOKE_COPY:
        return run_smoke_copy(arguments)
    return take_smoke_status(arguments[0])
