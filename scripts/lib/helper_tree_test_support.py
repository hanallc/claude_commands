"""Copy selected helper folders into a private fixture home."""

from __future__ import annotations

from functools import cache
import importlib.util
from itertools import takewhile
from pathlib import Path
import os
import shutil
from time import perf_counter
from typing import NamedTuple

SOURCE = Path(__file__).resolve().parents[2]
COPY_HELPERS = (
    "scripts/lib", "scripts/buildlog", "scripts/copies", "scripts/mac_test", "scripts/message",
    "scripts/production", "scripts/agents", "scripts/direct", "scripts/hooks", "scripts/lint", "scripts/herdr",
    "scripts/build_hold", "scripts/build_queue", "scripts/build_targets", "scripts/test_times", "scripts/aws_target",
    "scripts/worktree",
)
VERIFY_HELPERS = (*COPY_HELPERS, "scripts/whoami", "scripts/notify")
VERIFY_TEST_ENVIRONMENT = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TZ", "TMPDIR", "TERM",
    # Keep the test runner's Python process settings in fixture subprocesses.
    "PYTHON_CPU_COUNT", "PYTHONDONTWRITEBYTECODE",
})
# Every fixture says who started its queue requests, so the queue never refuses a test run.
FIXTURE_OWNER = "test fixture"


def verify_test_environment() -> dict[str, str]:
    """Read the allowed caller settings, set the fixture locale, and name the fixture owner."""
    environment = {name: value for name, value in os.environ.items() if name in VERIFY_TEST_ENVIRONMENT}
    environment["LANG"] = environment["LC_ALL"] = "C"
    environment["CLAUDE_SESSION_NAME"] = FIXTURE_OWNER
    return environment


class CopyTime(NamedTuple):
    seconds: float
    files: int
    bytes: int


COPY_TIMES: list[CopyTime] = []

# The gate sets both PEP 552 flags so Python checks the source hash at import.
CHECKED_HASH_HEADER = importlib.util.MAGIC_NUMBER + b"\x03\x00\x00\x00"


def copy_checked_bytecode(source: Path, destination: Path) -> None:
    """Copy current bytecode for a source that the fixture just copied."""
    cache_name = Path(importlib.util.cache_from_source(source.name)).name
    bytecode = source.parent / "__pycache__" / cache_name
    if bytecode.parent.is_symlink() or bytecode.is_symlink():
        return
    try:
        with bytecode.open("rb") as compiled:
            header = compiled.read(16)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        return
    if not header.startswith(CHECKED_HASH_HEADER) or header[8:] != importlib.util.source_hash(destination.read_bytes()):
        return

    target = destination.parent / "__pycache__" / cache_name
    if target.parent.is_symlink() or target.is_symlink() or target.exists():
        return
    try:
        target.parent.mkdir(exist_ok=True)
    except FileExistsError:
        return
    _ = shutil.copy2(bytecode, target)


@cache
def runtime_files() -> tuple[Path, ...]:
    """List runtime files and the test modules that fixture copies need."""
    helpers = {"test_config_form.py", "test_hang_guard.py", "test_models_registry.py", "test_support.py", "test_phase.py"}
    listed: list[Path] = []
    for folder in ("scripts", "config"):
        found: list[str] = []
        # os.walk enters no folder link; it lists each link as a folder, as the catalog needs.
        for directory, folders, names in os.walk(SOURCE / folder):
            folders[:] = [name for name in folders if name != "__pycache__"]
            found.extend(link for name in folders if os.path.islink(link := os.path.join(directory, name)))
            found.extend(path for name in names
                         if (not name.endswith(".py") or not name.startswith("test_") or name in helpers)
                         and os.path.isfile(path := os.path.join(directory, name)))
        listed.extend(path.relative_to(SOURCE) for path in sorted(map(Path, found)))
    return tuple(listed)


@cache
def helper_files(folders: tuple[str, ...]) -> tuple[Path, ...]:
    """Use the shared runtime catalog for the selected folders."""
    # A text match of the first parts gives the result of Path.is_relative_to at a small part of its cost.
    selected = tuple(Path(name).parts for name in ("scripts/lib", *folders))
    return tuple(relative for relative in runtime_files()
                 if any(relative.parts[:len(folder)] == folder for folder in selected))


def copy_helpers(home: Path, *folders: str) -> Path:
    """Copy helper folders without replacing the fixture's existing stubs."""
    began = perf_counter()
    installed = home / ".claude"
    installed.mkdir(parents=True, exist_ok=True)
    count = size = 0
    files = helper_files(tuple(folders))
    selected_files = frozenset(files)
    # A folder that mkdir made or found real stays real: the copy adds links only where no path exists.
    real_folders: set[Path] = set()
    for relative in files:
        destination = installed / relative
        if destination.is_symlink():
            target = Path(os.readlink(destination))
            if target.is_absolute() or not destination.resolve().is_relative_to(installed):
                raise ValueError(f"The fixture helper path leaves the copied tree: {destination}")
            continue
        for parent in destination.parents:
            if parent == home or parent in real_folders:
                break
            if parent.is_symlink():
                raise ValueError(f"The fixture helper path is a link: {parent}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        real_folders.update(takewhile(lambda parent: parent != home, destination.parents))
        if not destination.exists():
            source = SOURCE / relative
            if not source.is_symlink():
                _ = shutil.copy2(source, destination)
                if source.suffix == ".py":
                    copy_checked_bytecode(source, destination)
            elif (resolved := source.resolve()).is_dir():
                target = Path(os.readlink(source))
                if (target.is_absolute() or not resolved.is_relative_to(SOURCE)
                        or not any(member.is_relative_to(resolved.relative_to(SOURCE)) for member in files)):
                    raise ValueError(f"The fixture helper directory has no private copy: {source}")
                copied_directory = installed / resolved.relative_to(SOURCE)
                destination.symlink_to(os.path.relpath(copied_directory, destination.parent), target_is_directory=True)
            elif (not (target := Path(os.readlink(source))).is_absolute() and resolved.is_relative_to(SOURCE)
                    and resolved.relative_to(SOURCE) in selected_files):
                destination.symlink_to(target)
            else:
                _ = shutil.copy2(source, destination)
            count += 1
            size += destination.lstat().st_size
    COPY_TIMES.append(CopyTime(perf_counter() - began, count, size))
    return installed / "scripts"

