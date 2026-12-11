"""Check once whether a routing retry can wake, and name the paths to watch."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
from pathlib import Path
import sys
from typing import cast


def episode_is_assigned(state_file: Path, episode: str) -> bool:
    """Read an assignment as a wake signal without granting permission."""
    try:
        state = cast(object, json.loads(state_file.read_text()))
    except (OSError, ValueError):
        return False
    if not isinstance(state, dict):
        return False
    fields = cast(dict[str, object], state)
    current = fields.get("current_assignments")
    assignments = fields.get("assignments")
    if not isinstance(current, dict) or not isinstance(assignments, dict):
        return False
    key = cast(dict[str, object], current).get(episode)
    saved = cast(dict[str, object], assignments).get(key) if isinstance(key, str) else None
    if not isinstance(saved, dict):
        return False
    attempt = cast(dict[str, object], saved)
    permission = attempt.get("permission")
    if isinstance(permission, dict) and cast(dict[str, object], permission).get("kind") == "PermissionAvailable":
        return True
    assignment = attempt.get("assignment")
    destination = cast(dict[str, object], assignment).get("destination") if isinstance(assignment, dict) else None
    return isinstance(destination, dict) and cast(dict[str, object], destination).get("provider") == "local"


def watch_paths(holders: Path, release: Path, wake_files: tuple[Path, ...]) -> list[Path]:
    """Name each path whose change can wake a placement wait."""
    paths = [holders, release]
    for directory in (holders, release):
        try:
            with os.scandir(directory) as entries:
                found = sorted(Path(entry.path) for entry in entries)
        except (FileNotFoundError, NotADirectoryError):
            continue
        for path in found:
            paths.append(path)
            if path.is_dir():
                paths += [path / "current", path / "cycle.json"]
    return [*paths, *wake_files]


def stamp_line(path: Path) -> str | None:
    """Match the shell form `stat -L -c 'stamp %n %.9Y %i'`."""
    try:
        status = path.stat()
    except OSError:
        return None
    seconds, nanoseconds = divmod(status.st_mtime_ns, 1_000_000_000)
    return f"stamp {path} {seconds}.{nanoseconds:09d} {status.st_ino}"


def check_local_release(call_id: str, episode: str = "", *, provider_evidence_pending: bool = False,
                        wait_for_assignment: bool = False) -> list[str] | None:
    """Return None to wake, or the watch and stamp lines the shell compares until a change."""
    _ = call_id
    from scripts.build_targets import build_targets
    from scripts.build_targets.targets import Held, target_state
    from scripts.build_hold import build_hold
    from scripts.buildlog import store

    state_file = store.root() / "admission/state.json"
    wake_files = (state_file,) if episode else ()
    if provider_evidence_pending:
        wake_files += (state_file.with_name("queue.json"),)
    paths = watch_paths(build_hold.holder_directory(), build_hold.release_directory(), wake_files)
    # Stamp before reading state: a change after the read moves the stamp the shell compares.
    stamps = [line for path in paths if (line := stamp_line(path))] if sys.platform == "linux" else []
    held = isinstance(target_state(build_targets.local_target()), Held)
    if held == wait_for_assignment or (episode and episode_is_assigned(state_file, episode)):
        return None
    return [*(f"watch {path}" for path in paths), *stamps]


if __name__ == "__main__":
    # verify.sh runs one check per change; exit 3 means keep waiting on the printed paths.
    lines = check_local_release(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "",
                                provider_evidence_pending=len(sys.argv) > 3 and sys.argv[3] == "evidence",
                                wait_for_assignment=len(sys.argv) > 4 and sys.argv[4] == "assignment")
    if lines is not None:
        print("\n".join(lines))
        sys.exit(3)
