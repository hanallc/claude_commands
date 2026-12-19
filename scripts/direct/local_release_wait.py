"""Check once whether a routing retry can wake, and name the paths to watch."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
from pathlib import Path
import re
import sys
from typing import Final, cast

# The modules this command may load (List 2708); test_module_budget checks a full run against it.
MODULES: Final = frozenset({
    "scripts.agents.detached_run_record", "scripts.agents.worker_lifecycle", "scripts.alerts.switch",
    "scripts.build_hold.build_hold", "scripts.build_hold.override_guard", "scripts.build_hold.owning_session",
    "scripts.build_hold.shared_state_defaults", "scripts.build_targets.execution_transport",
    "scripts.build_targets.target_config", "scripts.build_targets.targets", "scripts.buildlog.repository",
    "scripts.buildlog.store", "scripts.lib.atomic_file", "scripts.lib.build_folder_names", "scripts.lib.cancellation",
    "scripts.lib.conf", "scripts.lib.conf_reads", "scripts.lib.file_lock", "scripts.lib.git_files",
    "scripts.lib.proc_text", "scripts.lib.process_failure", "scripts.lib.process_lineage", "scripts.lib.process_start",
    "scripts.lib.process_stat", "scripts.lib.process_stop", "scripts.lib.user_zone", "scripts.lib.verify_script_pin",
    "scripts.mac_test.cargo_manifest", "scripts.mac_test.eligibility", "scripts.mac_test.mirror_root",
    "scripts.message.send_result", "scripts.message.session_send", "scripts.production.hold_words",
    "argparse", "array", "ast", "base64", "binascii", "bisect", "bz2", "contextlib", "contextvars", "copy", "ctypes",
    "dataclasses", "datetime", "dis", "enum", "fcntl", "fnmatch", "gettext", "glob", "grp", "hashlib", "hmac",
    "inspect", "ipaddress", "json", "locale", "lzma", "math", "mmap", "ntpath", "opcode", "pathlib", "pwd", "random",
    "re", "secrets", "select", "selectors", "shlex", "shutil", "signal", "socket", "string", "struct", "subprocess",
    "tempfile", "textwrap", "threading", "token", "tokenize", "tomllib", "traceback", "typing", "urllib", "uuid",
    "warnings", "weakref", "zlib", "zoneinfo",
})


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
    from scripts.build_targets import target_config
    from scripts.build_targets.targets import Held, target_state
    from scripts.build_hold import build_hold
    from scripts.buildlog import store

    state_file = store.root() / "admission/state.json"
    wake_files: tuple[Path, ...] = ()
    if episode:
        # The service publishes wake signals only for single, safe file names.
        if episode in (".", "..") or not re.fullmatch(r"[A-Za-z0-9._-]+", episode):
            wake_files = (state_file,)
        else:
            marker = state_file.parent / "episodes" / episode
            # Keep the file watch during startup so a replacement after creation also wakes the shell.
            wake_files = (marker,) if marker.exists() else (marker, marker.parent)
    elif provider_evidence_pending:
        wake_files = (state_file.with_name("queue.json"),)
    paths = watch_paths(build_hold.holder_directory(), build_hold.release_directory(), wake_files)
    # Stamp before reading state: a change after the read moves the stamp the shell compares.
    stamps = [line for path in paths if (line := stamp_line(path))] if sys.platform == "linux" else []
    held = isinstance(target_state(target_config.local_target()), Held)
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
