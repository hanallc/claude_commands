"""Read and save peer reports for broadcast delivery."""

import json
import os
import re
from pathlib import Path
from typing import cast

from scripts.lib import atomic_file, file_lock

PEER_NOTICE = "BROADCAST_NOTICE="


def peer_proof_path(delivery_id: str, *, origin: bool = False) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", delivery_id):
        raise ValueError("invalid broadcast delivery ID")
    folder = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "broadcast-deliveries"
    return folder / (f"{delivery_id}.origin.json" if origin else f"{delivery_id}.json")


def parse_peer_notices(text: str) -> list[str]:
    """Check the report before the sender uses its lines."""
    value = cast(object, json.loads(text))
    if not isinstance(value, list) or not all(isinstance(line, str) for line in cast(list[object], value)):
        raise ValueError("Invalid peer report.")
    return cast(list[str], value)


def completed_peer_notices(identifier: str) -> list[str]:
    path = peer_proof_path(identifier).with_suffix(".notices.complete.json")
    return parse_peer_notices(path.read_text())


def save_peer_notices(identifier: str, lines: list[str], *, complete: bool = False) -> list[str]:
    """Keep each failed send available to the origin even if the peer stops."""
    path = peer_proof_path(identifier).with_suffix(".notices.json")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with file_lock.exclusive(path.with_suffix(".lock")):
        try:
            saved = parse_peer_notices(path.read_text())
        except FileNotFoundError:
            saved = []
        combined = list(dict.fromkeys([*saved, *lines]))
        # The final snapshot is its own completion marker, even for an empty report.
        if complete:
            atomic_file.write_text_atomic(path.with_suffix(".complete.json"), json.dumps(combined))
        elif combined != saved or not path.exists():
            atomic_file.write_text_atomic(path, json.dumps(combined))
        return combined
