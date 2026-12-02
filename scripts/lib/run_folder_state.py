"""Identify private test runs without importing the build tools."""
from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import sys


TEST_RUN_FOLDER_ENV = "DEVTOOLS_TEST_RUN_FOLDER"
GATE_MODULE_TEMP_DIR = "GATE_MODULE_TEMP_DIR"
_GATE_RUN_FOLDER_ENV = "DEVTOOLS_GATE_RUN_FOLDER"


def inherited_test_run_folder() -> Path | None:
    """Read the test run folder that the parent gave this process."""
    inherited = os.environ.get(TEST_RUN_FOLDER_ENV)
    return Path(inherited).resolve() if inherited else None


# The allocator owns the process mark. Callers that only need the folder can skip its imports.
test_run_folder: Callable[[], Path | None] = inherited_test_run_folder


def _initial_environment_value(name: str) -> str:
    if sys.platform == "linux":
        prefix = os.fsencode(name) + b"="
        with suppress(OSError):
            for field in Path("/proc/self/environ").read_bytes().split(b"\0"):
                if field.startswith(prefix):
                    return os.fsdecode(field[len(prefix):])
    return ""


def process_environment_value(name: str) -> str:
    """Read an inherited mark even if a test removed it from the environment."""
    current = os.environ.get(name)
    return current if current is not None else _initial_environment_value(name)


def _initial_test_folder(name: str) -> Path | None:
    value = _initial_environment_value(name) or os.environ.get(name, "")
    return Path(value).resolve() if value else None


_INITIAL_MODULE_FOLDER = _initial_test_folder(GATE_MODULE_TEMP_DIR)
_INITIAL_TEST_RUN_FOLDER = _initial_test_folder(TEST_RUN_FOLDER_ENV)


def controller_test_root() -> Path | None:
    """Use the module or direct test folder unless it belongs to the real gate."""
    module = os.environ.get(GATE_MODULE_TEMP_DIR, "")
    if module and (folder := Path(module)).is_absolute():
        return folder
    if _INITIAL_MODULE_FOLDER is not None:
        return _INITIAL_MODULE_FOLDER
    folder = test_run_folder() or _INITIAL_TEST_RUN_FOLDER
    if folder is not None and str(folder) != process_environment_value(_GATE_RUN_FOLDER_ENV):
        return folder
    return None


@contextmanager
def mark_gate_run_folder(folder: Path) -> Generator[None]:
    """Mark the real gate's allocation without removing its other private paths."""
    previous = os.environ.get(_GATE_RUN_FOLDER_ENV)
    os.environ[_GATE_RUN_FOLDER_ENV] = str(folder.resolve())
    try:
        yield
    finally:
        if previous is None:
            _ = os.environ.pop(_GATE_RUN_FOLDER_ENV, None)
        else:
            os.environ[_GATE_RUN_FOLDER_ENV] = previous
