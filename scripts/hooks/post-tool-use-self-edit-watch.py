#!/usr/bin/env python3
"""Watch code edits by unit directors and showrunners."""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import cast

from scripts.lib import atomic_file, conf, file_lock
from scripts.lib.display_text import display_field


CODE_SUFFIXES = frozenset((
    ".asm", ".bash", ".c", ".cc", ".cjs", ".clj", ".cmake", ".cpp", ".cs", ".css", ".cu", ".cxx",
    ".dart", ".el", ".ex", ".exs", ".fish", ".fs", ".fsx", ".go", ".h", ".hh", ".hpp", ".hs",
    ".html", ".java", ".jl", ".js", ".jsx", ".kt", ".kts", ".lua", ".m", ".mjs", ".mm", ".nix",
    ".php", ".pl", ".ps1", ".py", ".pyi", ".rb", ".rs", ".s", ".scala", ".sh", ".sql",
    ".svelte", ".swift", ".ts", ".tsx", ".vue", ".zig", ".zsh",
))
CODE_NAMES = frozenset(("CMakeLists.txt", "Containerfile", "Dockerfile", "GNUmakefile", "Justfile", "Makefile", "justfile", "makefile"))


class WatchClock(Enum):
    NOT_STARTED = "not started"


@dataclass(frozen=True)
class WatchState:
    edit_times: tuple[float, ...] = ()
    clock_start: float | WatchClock = WatchClock.NOT_STARTED
    message_sent: bool = False


def _record(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError("expected a JSON object")
    return cast(dict[str, object], value)


def _timestamp(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("invalid watch timestamp")
    return float(value)


def _read_state(path: Path) -> WatchState:
    try:
        fields = _record(cast(object, json.loads(path.read_text(encoding="utf-8"))))
    except FileNotFoundError:
        return WatchState()
    times, start, sent = fields["edit_times"], fields["clock_start"], fields["message_sent"]
    if not isinstance(times, list) or not isinstance(sent, bool) or (sent and start is None):
        raise ValueError(f"invalid watch state in {path}")
    return WatchState(tuple(_timestamp(value) for value in cast(list[object], times)),
                      WatchClock.NOT_STARTED if start is None else _timestamp(start), sent)


def _save_state(path: Path, state: WatchState) -> None:
    clock = state.clock_start
    atomic_file.write_locked_atomic(path, json.dumps({
        "edit_times": state.edit_times,
        "clock_start": None if clock is WatchClock.NOT_STARTED else clock,
        "message_sent": state.message_sent,
    }) + "\n", mode=0o600)


def _is_code(path: Path, cwd: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix and suffix not in CODE_SUFFIXES and path.name not in CODE_NAMES:
        return False
    folders = path.parts[:-1]
    if any(parent == "docs" and child in ("plans", "as-built") for parent, child in zip(folders, folders[1:])):
        return False
    if path.is_relative_to(cwd) and path.relative_to(cwd).parts[:1] in (("memory",), ("memories",)):
        return False
    if any(
        folder in ("memory", "memories") and any(root.startswith((".claude", ".codex")) for root in folders[:index])
        for index, folder in enumerate(folders)
    ):
        return False
    if suffix or path.name in CODE_NAMES:
        return True
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(2) == b"#!"


def _edited_code(payload: dict[str, object]) -> set[Path]:
    tool, directory, inputs = payload.get("tool_name"), payload.get("cwd"), payload.get("tool_input")
    if tool not in ("Edit", "MultiEdit", "Write", "apply_patch") or not isinstance(inputs, dict):
        return set()
    fields = cast(dict[str, object], inputs)
    cwd = Path(directory).resolve() if isinstance(directory, str) else Path.cwd()
    if tool == "apply_patch":
        from scripts.lib.patch_text import patch_paths

        patch = fields.get("command")
        names = patch_paths(patch) if isinstance(patch, str) else []
    else:
        file = fields.get("file_path")
        names = [file] if isinstance(file, str) and file else []
    paths = {(cwd / name).resolve() for name in names}
    return {path for path in paths if _is_code(path, cwd)}


def _fast_track_paths() -> set[Path]:
    from scripts.production import fast_track

    return {
        (Path(row["repo"]) / path).resolve()
        for row in fast_track.records()
        if row["review"] == "pending" and row["repo"]
        for path in row["paths"]
    }


def _next_state(previous: WatchState, *, root: Path, now: float, count: int, limit: int, span: int) -> WatchState:
    cutoff = now - span
    recent = tuple(stamp for stamp in previous.edit_times if cutoff < stamp <= now)
    if not recent:
        for path in root.glob("*.json"):
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
        previous = WatchState()
    edits = recent + (now,) * count
    if previous.message_sent:
        return replace(previous, edit_times=edits)
    if len(edits) < limit:
        return WatchState(edits)

    from scripts.production import hold_registry
    from scripts.whoami import quota_state

    if quota_state.no_worker_mode():
        return WatchState(edits)
    active = hold_registry.read_in_force(datetime.fromtimestamp(now, UTC))
    if isinstance(active, hold_registry.RegistryReadError) or active:
        return WatchState(edits)
    clock = previous.clock_start
    prior_count = sum(cutoff <= stamp <= now for stamp in previous.edit_times)
    if clock is WatchClock.NOT_STARTED or clock > now or prior_count < limit:
        clock = now
    return WatchState(edits, clock)


def _record_edits(session_id: str, count: int) -> None:
    settings = conf.read("holds")
    limit, minutes = settings.whole("watch_edit_count"), settings.whole("watch_minutes")
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "holds-watch"
    root.mkdir(parents=True, exist_ok=True)
    state_path, lock_path = root / f"{session_id}.json", root / "watch.lock"
    with file_lock.exclusive(lock_path):
        previous = _read_state(state_path)
        now, span = time.time(), minutes * 60
        current = _next_state(previous, root=root, now=now, count=count, limit=limit, span=span)
        clock = current.clock_start
        if clock is WatchClock.NOT_STARTED or current.message_sent:
            _save_state(state_path, current)
            return

        from scripts.hooks import conversation_pause
        from scripts.production import staff

        record = staff.local_snapshot()
        if not conversation_pause.is_showrunner_or_unit_director(session_id, record=record):
            state_path.unlink(missing_ok=True)
            return
        _save_state(state_path, current)
        message_due = now - clock >= span
    if not message_due:
        return

    from scripts.production import producer_map, unrouted_alert

    record = staff.snapshot()
    row = record.by_current_session(session_id)
    mapped = producer_map.producer_for(row.id, record) if row is not None else producer_map.NO_ROW
    name = display_field(row.name) if row is not None else session_id
    if not isinstance(mapped, producer_map.MappedProducer):
        raise ValueError(f"no producer for {name}")
    text = (f"{name} made {len(current.edit_times)} code edits in the last {minutes} minutes "
            "and did not give that work to a worker. Tell it to use its workers.")
    send = conf.read("send")
    timeout = send.number("delivery_timeout") + send.number("caller_margin_seconds")
    unrouted_alert.send_message(f"staff:{mapped.producer.id}", "self-edit watch", text,
                                 timeout=timeout, key=f"self-edit-watch:{session_id}:{clock}")
    with file_lock.exclusive(lock_path):
        saved = _read_state(state_path)
        _save_state(state_path, replace(saved, clock_start=clock, message_sent=True))


def _watch(payload: dict[str, object]) -> None:
    session_id = payload.get("session_id")
    if "agent_id" in payload or not isinstance(session_id, str) or not session_id:
        return
    if Path(session_id).name != session_id or session_id in (".", ".."):
        raise ValueError("invalid session_id")
    paths = _edited_code(payload)
    if not paths:
        return

    count = len(paths - _fast_track_paths())
    if count:
        _record_edits(session_id, count)


def main() -> None:
    """Record a completed edit without sending a hook decision."""
    try:
        _watch(_record(cast(object, json.load(sys.stdin))))
    except Exception as error:
        print(f"self-edit watch: {display_field(str(error)) or type(error).__name__}", file=sys.stderr)


if __name__ == "__main__":
    main()
