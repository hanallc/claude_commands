"""Read recorded wait holders without the full hold fixture imports.

The target wait script runs in each verify pass, so it imports only this module.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import cast

from scripts.direct.local_release_wait import episode_is_assigned
from scripts.direct.wait_for_test_state import wait_for_file, wait_until


def wait_rows(session: Path) -> list[dict[str, object]]:
    """Read the recorder's wait events from its private history."""
    state = cast(dict[str, object], json.loads((session / "progress_history_state.json").read_text()))
    return [row for line in Path(cast(str, state["history_file"])).read_text().splitlines(keepends=True)
            if line.endswith("\n")
            and str((row := cast(dict[str, object], json.loads(line)))["event_type"]).startswith("wait_")]


def recorded_holders(rows: list[dict[str, object]]) -> list[object]:
    return [row["holder"] for row in rows if row["event_type"] in ("wait_started", "wait_holder_seen")]


def wait_for_target_holder(episode: str) -> None:
    """Pause when the recorder writes a new holder entry."""
    root = Path(os.environ["PACKAGE_ROOT"])
    session = Path(os.environ["UNIT_RUN_DIR"])
    pauses = int(os.environ["TEST_TARGET_PAUSES"])
    admission = Path(os.environ["TEST_TARGET_ADMISSION"])
    snapshot = admission / "queue.json"
    state = admission / "state.json"

    def snapshot_version() -> tuple[int, int] | None:
        try:
            status = snapshot.stat()
        except FileNotFoundError:
            return None
        return status.st_ino, status.st_mtime_ns

    previous = snapshot_version()
    for number in range(1, pauses + 1):
        resume = root / f"target-resume-{number}"
        if resume.exists():
            continue
        if len(recorded_holders(wait_rows(session))) >= number:
            (root / f"target-holder-{number}").touch()
            wait_for_file(resume)
            return
        break
    # The next pass can publish new provider evidence.
    wait_until(lambda: snapshot_version() != previous or episode_is_assigned(state, episode), admission)
