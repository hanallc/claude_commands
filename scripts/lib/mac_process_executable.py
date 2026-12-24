"""Read macOS process information from libproc."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import ctypes
import os
from struct import Struct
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


@dataclass(frozen=True)
class MacProcessUniqueIds:
    unique_id: int
    original_parent_unique_id: int


# struct proc_uniqidentifierinfo has 56 bytes. Read p_uniqueid and p_puniqueid.
_PROCESS_UNIQUE_IDS = Struct("=16xQQ24x")


def mac_process_unique_ids(pid: int) -> MacProcessUniqueIds:
    """Read the unique IDs of a process and its original parent."""
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    read_info = cast(Callable[[int, int, ctypes.c_uint64, object, int], int], library.proc_pidinfo)
    size = _PROCESS_UNIQUE_IDS.size
    buffer = ctypes.create_string_buffer(size)
    _ = ctypes.set_errno(0)
    if read_info(pid, 17, ctypes.c_uint64(0), buffer, size) != size:  # PROC_PIDUNIQIDENTIFIERINFO
        raise OSError(ctypes.get_errno(), "cannot read the macOS process unique IDs")
    unique_id, original_parent_unique_id = cast(tuple[int, int], _PROCESS_UNIQUE_IDS.unpack(buffer))
    return MacProcessUniqueIds(unique_id, original_parent_unique_id)
