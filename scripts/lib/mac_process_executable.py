"""Read the executable path that macOS reports for a process."""
from __future__ import annotations

from collections.abc import Callable
import ctypes
import os
from typing import cast, final


@final
class MacProcessExecutable:
    """Read executable paths from libproc."""

    def __init__(self, library: ctypes.CDLL | None = None) -> None:
        if library is None:
            library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self._read_path = cast(Callable[[int, object, int], int], library.proc_pidpath)

    def __call__(self, pid: int) -> str:
        buffer = ctypes.create_string_buffer(4096)  # PROC_PIDPATHINFO_MAXSIZE
        _ = ctypes.set_errno(0)
        size = self._read_path(pid, buffer, ctypes.sizeof(buffer))
        if not 0 < size < ctypes.sizeof(buffer):
            raise OSError(ctypes.get_errno(), "cannot read the macOS executable path")
        raw = ctypes.string_at(buffer, size + 1)
        if raw.find(b"\0") != size or not os.path.isabs(raw[:-1]):
            raise OSError("cannot verify the macOS executable path")
        return os.fsdecode(raw[:-1])
