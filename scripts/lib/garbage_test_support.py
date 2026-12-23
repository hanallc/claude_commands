"""Count the objects that a call leaves for the cycle collector."""

import gc
from collections.abc import Callable


def loop_objects(call: Callable[[], object]) -> int:
    """Give the number of objects that only a full collection can free after the call."""
    enabled = gc.isenabled()
    _ = gc.collect()
    gc.disable()
    try:
        _ = call()
        return gc.collect()
    finally:
        if enabled:
            gc.enable()
