"""Hold the Firefox profile folder of one page picture."""
from __future__ import annotations

import errno
import fcntl
import os
import shutil
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

# Firefox waits for its profile writes, so a busy disk can delay a picture past its time limit.
MEMORY_ROOT = Path("/dev/shm")
# One profile uses about 12 MB.
MEMORY_FREE_BYTES = 256 * 1024 * 1024
PREFIX = "console-capture-"


@dataclass(frozen=True)
class CaptureProfile:
    """A locked profile folder. Firefox inherits the lock, so the lock ends only after both programs end."""
    folder: Path
    lock: int


def _lock_folder(held: ExitStack, folder: Path) -> int:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    _ = held.callback(os.close, descriptor)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return descriptor


def _new_profile(held: ExitStack, root: Path | None, settings: str) -> CaptureProfile:
    folder = Path(held.enter_context(tempfile.TemporaryDirectory(prefix=PREFIX, dir=root)))
    lock = _lock_folder(held, folder)
    _ = (folder / "user.js").write_text(settings, encoding="utf-8")
    return CaptureProfile(folder, lock)


def _memory_profile(held: ExitStack, settings: str) -> CaptureProfile:
    if shutil.disk_usage(MEMORY_ROOT).free < MEMORY_FREE_BYTES:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    with ExitStack() as attempt:
        profile = _new_profile(attempt, MEMORY_ROOT, settings)
        _ = held.enter_context(attempt.pop_all())
    return profile


@contextmanager
def capture_profile(settings: str) -> Generator[CaptureProfile]:
    """Make a profile in memory, or in the temporary folder when memory refuses it. Remove it at the end."""
    with ExitStack() as held:
        try:
            profile = _memory_profile(held, settings)
        except OSError:
            profile = _new_profile(held, None, settings)
        yield profile


def remove_left_profiles() -> None:
    """Remove each profile that a stopped server left in memory. Keep a profile that a program still holds.

    A new folder is empty until its server locks it, so an empty folder stays.
    """
    for folder in MEMORY_ROOT.glob(PREFIX + "*"):
        with suppress(OSError), ExitStack() as held:
            _ = _lock_folder(held, folder)
            if any(folder.iterdir()):
                shutil.rmtree(folder)
