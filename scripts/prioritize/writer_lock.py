#!/usr/bin/env -S ${HOME}/.claude/scripts/lib/py
"""Crash-safe single-writer lock shared by Hanadocs prioritization tools."""

from __future__ import annotations

import argparse
import fcntl
import os
import sys
import time
from collections.abc import Generator, Sequence
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import cast


# One release only: programs of the old version hold this lock. The next change removes it.
OLD_LOCK_PATH = Path("/tmp/hanadocs-prioritize/writer.lock")


class WriterLockError(RuntimeError):
    """The shared writer lock could not be acquired safely."""


def default_lock_path() -> Path:
    """Return the lock path in the state folder of the current environment."""

    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(state) / "hanadocs-prioritize/writer.lock"


def _wait_for_lock(descriptor: int, path: Path, deadline: float) -> None:
    while True:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise WriterLockError(
                    f"timed out waiting for prioritization writer lock: {path}"
                )
            time.sleep(0.1)


@contextmanager
def _old_writer_lock(deadline: float) -> Generator[None]:
    """Hold the old lock if its file exists. Create nothing."""

    try:
        stream = OLD_LOCK_PATH.open("rb")
    except FileNotFoundError:
        yield
        return
    with stream:
        _wait_for_lock(stream.fileno(), OLD_LOCK_PATH, deadline)
        yield


@contextmanager
def acquire_writer_lock(
    path: Path | None = None,
    *,
    timeout_seconds: float = 30.0,
) -> Generator[None]:
    """Hold the lock at the path, or the default lock. Wait for a bounded interval.

    The operating system releases the lock when the process ends.
    """

    deadline = time.monotonic() + timeout_seconds
    with ExitStack() as locks:
        if path is None:
            locks.enter_context(_old_writer_lock(deadline))
            path = default_lock_path()
        locks.enter_context(_writer_lock(path, deadline))
        yield


@contextmanager
def _writer_lock(path: Path, deadline: float) -> Generator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        _wait_for_lock(descriptor, path, deadline)
        owner = f"pid={os.getpid()} acquired={time.time_ns()}\n".encode("ascii")
        _ = os.ftruncate(descriptor, 0)
        _ = os.lseek(descriptor, 0, os.SEEK_SET)
        _ = os.write(descriptor, owner)
        _ = os.fsync(descriptor)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            _ = os.close(descriptor)


def _descriptor_is_locked(descriptor: int) -> bool:
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(descriptor, fcntl.LOCK_UN)
    return False


def _old_lock_is_held() -> bool:
    try:
        stream = OLD_LOCK_PATH.open("rb")
    except FileNotFoundError:
        return False
    with stream:
        return _descriptor_is_locked(stream.fileno())


def lock_is_held(path: Path | None = None) -> bool:
    """Return whether another process holds the lock at the path, or the default lock."""

    if path is None:
        if _old_lock_is_held():
            return True
        path = default_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        return _descriptor_is_locked(descriptor)
    finally:
        _ = os.close(descriptor)


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument(
        "--status",
        action="store_true",
        help="print whether the shared writer lock is held",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _argument_parser().parse_args(argv)
    status = cast(bool, arguments.status)
    if not status:
        _argument_parser().error("only --status is supported")
    held = lock_is_held()
    print("held" if held else "free")
    return 1 if held else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except WriterLockError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from error
