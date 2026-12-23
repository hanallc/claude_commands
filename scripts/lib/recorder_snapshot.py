"""Read and validate a saved recorder snapshot."""

import json
from pathlib import Path
from typing import cast

STATE_FILENAME = "progress_history_state.json"


class OldRecorderState(RuntimeError):
    """The recorder cannot read the old state shape."""

    def __init__(self, path: Path) -> None:
        super().__init__(
            f"Recorder state {path} has the old shape from before the 11-19 conversion and cannot be read. "
            + "No converter remains."
        )


def require_current_shape(path: Path, state: dict[str, object]) -> None:
    """Check the shape before interpreting the recorder state."""
    if "phase_last_percent" in state:
        raise OldRecorderState(path)


def read_state(path: Path) -> dict[str, object]:
    """Read the current shape of the recorder state."""
    value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    if not isinstance(value, dict):
        raise ValueError(f"Invalid progress state: {path}")
    state = cast(dict[str, object], value)
    require_current_shape(path, state)
    return state
