"""Resolve the production message paths before a test changes its home."""
from pathlib import Path
from typing import NamedTuple


class MessagePaths(NamedTuple):
    state: Path
    pause_holds: Path


def message_paths(home: Path, xdg_state: str) -> MessagePaths:
    default = home / ".local/state"
    return MessagePaths(Path(xdg_state or default) / "message", default / "adhoc_review/.pause-holds")
