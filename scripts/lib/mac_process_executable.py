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
class MacProcessParentAndUser:
    parent_pid: int
    effective_uid: int


# struct proc_bsdinfo has 136 bytes. Read pbi_pid, pbi_ppid, and pbi_uid.
_BSD_PROCESS_IDS = Struct("=12xIII112x")


def mac_process_parent_and_user(pid: int) -> MacProcessParentAndUser:
    """Read the parent PID and effective UID from one process record."""
    library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    read_info = cast(Callable[[int, int, ctypes.c_uint64, object, int], int], library.proc_pidinfo)
    size = _BSD_PROCESS_IDS.size
    buffer = ctypes.create_string_buffer(size)
    _ = ctypes.set_errno(0)
    if read_info(pid, 3, ctypes.c_uint64(0), buffer, size) != size:  # PROC_PIDTBSDINFO
        raise OSError(ctypes.get_errno(), "cannot read the macOS process record")
    read_pid, parent_pid, effective_uid = cast(tuple[int, int, int], _BSD_PROCESS_IDS.unpack(buffer))
    if read_pid != pid:
        raise OSError("cannot verify the macOS process record")
    return MacProcessParentAndUser(parent_pid, effective_uid)
