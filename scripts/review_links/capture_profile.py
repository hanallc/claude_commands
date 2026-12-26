"""Hold the Firefox profile folder of one page picture."""
from __future__ import annotations

import fcntl
import os
import shutil
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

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


@contextmanager
def capture_profile(settings: str) -> Generator[CaptureProfile]:
    """Make a locked profile in the temporary folder. Remove it at the end."""
    with ExitStack() as held:
        folder = Path(held.enter_context(tempfile.TemporaryDirectory(prefix=PREFIX)))
        lock = _lock_folder(held, folder)
        _ = (folder / "user.js").write_text(settings, encoding="utf-8")
        yield CaptureProfile(folder, lock)


def remove_left_profiles() -> None:
    """Remove each profile that a stopped server left. Keep a profile that a program still holds.

    A new folder is empty until its server locks it, so do not lock an empty folder.
    """
    for folder in Path(tempfile.gettempdir()).glob(PREFIX + "*"):
        with suppress(OSError), ExitStack() as held:
            if any(folder.iterdir()):
                _ = _lock_folder(held, folder)
                shutil.rmtree(folder)
