"""Read and validate retained pane launch records."""
from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, cast


class LaunchOptions(TypedDict):
    """Retain pane placement, launch options, and process generation evidence."""

    pane_id: str
    model: str
    codex_policy: NotRequired[list[str]]
    plugin_directories: NotRequired[list[str]]
    remote_control: bool
    environment: dict[str, str]
    # False when the launch flags could not be read: a restore refuses it.
    flags_read: bool
    ended: NotRequired[bool]
    written_at: str
    pid: NotRequired[int]
    proc_start: NotRequired[str]
    retirement_write_id: NotRequired[str]
    producer_binding: NotRequired[bool]
    profile_revision: NotRequired[str]
    implicit_claude_home: NotRequired[str]


class StaffPaneLaunch(LaunchOptions):
    """Staff supplies every fact for this retained member reference."""

    staff_id: str


class NativePaneLaunch(LaunchOptions):
    """An unstaffed conversation retains its native identity and launch facts."""

    session_id: str
    name: str
    cwd: str
    kind: NotRequired[Literal["claude", "codex"]]
    config_dir: NotRequired[str]


PaneLaunch = StaffPaneLaunch | NativePaneLaunch


_pane_publication_directories: ContextVar[frozenset[Path]] = ContextVar("publication_directories", default=frozenset())


@contextmanager
def pane_publication_lock(directory: Path) -> Generator[None]:
    """Lock the pane directory and complete any interrupted producer publication."""
    from scripts.lib import atomic_file

    directory = directory.absolute()
    held = _pane_publication_directories.get()
    if directory in held:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / ".publication.lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        scope = _pane_publication_directories.set(held | {directory})
        try:
            journal = directory / ".producer-publication"
            if journal.exists():
                pending = cast(dict[str, dict[str, PaneLaunch]], json.loads(journal.read_text(encoding="utf-8")))
                for filename, entries in pending.items():
                    if Path(filename).name != filename or not filename.endswith(".json"):
                        raise ValueError("invalid producer publication recovery path")
                    atomic_file.write_text_atomic(directory / filename, json.dumps(entries, indent=2, sort_keys=True) + "\n")
                journal.unlink()
            yield
        finally:
            _pane_publication_directories.reset(scope)


def record_directory() -> Path:
    return Path(os.environ.get("HERDR_PANE_RECORD_DIR") or Path.home() / ".local/state/herdr-panes")


def read_entries(path: Path) -> dict[str, object]:
    if not path.parent.exists():
        return {}
    with pane_publication_lock(path.parent):
        return _read_pane_entries(path)


def _read_pane_entries(path: Path) -> dict[str, object]:
    try:
        value = cast(object, json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{path}: pane records must be an object")
    return cast(dict[str, object], value)


def validate_pane_launch(path: Path, pane_id: str, value: object, *, required_strings: frozenset[str]) -> PaneLaunch:
    location = f"{path}: pane {pane_id}"
    if not isinstance(value, dict):
        raise ValueError(f"{location}: launch must be an object")
    launch = cast(dict[str, object], value)
    staffed = "staff_id" in launch
    if staffed:
        if any(field in launch for field in ("session_id", "name", "cwd", "kind", "config_dir")):
            raise ValueError(f"{location}: a staffed launch keeps only its staff reference")
        required_strings = (required_strings - {"session_id", "name", "cwd", "kind", "config_dir"}) | {"staff_id"}
    else:
        _ = saved_kind(cast(NativePaneLaunch, cast(object, launch)))
    for field in ("pane_id", "session_id", "staff_id", "config_dir", "cwd", "name", "model", "written_at",
                  "retirement_write_id", "profile_revision"):
        if field not in launch and field not in required_strings:
            continue
        if not isinstance(launch.get(field), str):
            raise ValueError(f"{location}: {field} must be a string")
    for field in ("remote_control", "flags_read", "ended", "producer_binding"):
        if field not in launch:
            continue
        if not isinstance(launch.get(field), bool):
            raise ValueError(f"{location}: {field} must be a boolean")
    if "implicit_claude_home" in launch:
        home = launch["implicit_claude_home"]
        if not isinstance(home, str) or not Path(home).is_absolute():
            raise ValueError(f"{location}: implicit_claude_home must be an absolute path")
    environment = launch.get("environment")
    if (not isinstance(environment, dict)
            or not all(isinstance(name, str) and isinstance(setting, str)
                       for name, setting in cast(dict[object, object], environment).items())):
        raise ValueError(f"{location}: environment must contain string names and settings")
    if "plugin_directories" in launch:
        directories = launch["plugin_directories"]
        if (not isinstance(directories, list)
                or not all(isinstance(directory, str) and directory
                           for directory in cast(list[object], directories))):
            raise ValueError(f"{location}: plugin_directories must contain nonempty paths")
    if "codex_policy" in launch:
        policy = launch["codex_policy"]
        if not isinstance(policy, list) or not all(isinstance(value, str) for value in cast(list[object], policy)):
            raise ValueError(f"{location}: codex_policy must contain strings")
    return cast(PaneLaunch, cast(object, launch))


def saved_kind(entry: NativePaneLaunch) -> Literal["claude", "codex"]:
    """Read the backend field in unstaffed or newly observed launch evidence."""
    kind = entry.get("kind", "claude")
    if kind not in ("claude", "codex"):
        raise ValueError(f"invalid retained agent kind: {kind!r}")
    return kind


def launched_kind(entry: PaneLaunch) -> Literal["claude", "codex"]:
    """Read the program of a saved launch without the staff record."""
    if "kind" in entry:
        return saved_kind(cast(NativePaneLaunch, entry))
    # A staff entry has no kind. A Codex launch records its policy even when it has no policy arguments.
    return "codex" if "codex_policy" in entry else "claude"


def read_strict(path: Path) -> dict[str, PaneLaunch]:
    """Require identity evidence; refuse damage in any present launch field."""
    required_strings = frozenset({"session_id", "written_at"})
    return {pane: validate_pane_launch(path, pane, value, required_strings=required_strings)
            for pane, value in read_entries(path).items()}


@dataclass(frozen=True)
class LaunchPublication:
    """The source file and exact retained launch before a replacement."""

    path: Path
    entry: PaneLaunch


def newest_publication(directory: Path, references: Sequence[str]) -> LaunchPublication | None:
    """Read the newest retained publication for the supplied session references."""
    matches = [LaunchPublication(path, entry)
               for path in sorted(directory.glob("*.json"))
               for entry in read_strict(path).values()
               if entry.get("staff_id") in references or entry.get("session_id") in references]
    return max(matches, key=lambda publication: publication.entry["written_at"], default=None)
