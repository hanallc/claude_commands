"""Give free memory back to the system."""
import ctypes
import gc
from typing import cast


def release_free_memory() -> None:
    """Release cycles and return free heap pages when the allocator supports it."""
    _ = gc.collect()
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (AttributeError, OSError):
        return
    trim.argtypes = [ctypes.c_size_t]
    trim.restype = ctypes.c_int
    _ = cast(int, trim(0))
