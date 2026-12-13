"""Track the private folder for the current test run."""

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path

TEST_RUN_FOLDER_ENV = "DEVTOOLS_TEST_RUN_FOLDER"
_test_run_folder: Path | None = None


@contextmanager
def mark_test_run_folder(folder: Path) -> Generator[None]:
    """Set the private folder for the scope of the test run."""
    global _test_run_folder
    previous = _test_run_folder
    _test_run_folder = folder.resolve()
    try:
        yield
    finally:
        _test_run_folder = previous


def active_test_run_folder() -> Path | None:
    """Return the private folder set by this process or its parent."""
    if _test_run_folder is not None:
        return _test_run_folder
    inherited = os.environ.get(TEST_RUN_FOLDER_ENV)
    return Path(inherited) if inherited else None
