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


def process_environment_value(name: str) -> str:
    """Read an inherited mark even if a test removed it from the environment."""
    current = os.environ.get(name)
    if current is not None:
        return current
    if sys.platform == "linux":
        prefix = os.fsencode(name) + b"="
        with suppress(OSError):
            for field in Path("/proc/self/environ").read_bytes().split(b"\0"):
                if field.startswith(prefix):
                    return os.fsdecode(field[len(prefix):])
    return ""


def controller_test_root() -> Path | None:
    """Use the module or direct test folder unless it belongs to the real gate."""
    module = process_environment_value(GATE_MODULE_TEMP_DIR)
    if module and (folder := Path(module)).is_absolute():
        return folder
    folder = test_run_folder()
    if folder is None and (inherited := process_environment_value(TEST_RUN_FOLDER_ENV)):
        folder = Path(inherited).resolve()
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
