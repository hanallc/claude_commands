"""Keep style fixtures away from the build disk; another build can hold each write there for seconds."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
import tempfile

from scripts.lib import build_folders
from scripts.lib.fsync_test_support import disk_syncs_skipped
from scripts.lib.testing_folders import PreparedTestRunsParent, test_run_folder


MEMORY_ROOT = Path("/dev/shm")


@contextmanager
def fast_fixture_storage() -> Generator[None]:
    """Put new temporary folders in memory and skip disk syncs.

    A child program still syncs its files. In memory, such a sync costs no time.
    A machine without a memory root keeps the run's own folder on disk. There, a sync of a child program still waits.
    The next run removes the folder of a stopped run.
    """
    with disk_syncs_skipped():
        if not MEMORY_ROOT.is_dir() or Path(tempfile.gettempdir()).resolve().is_relative_to(MEMORY_ROOT):
            yield
            return
        parent = MEMORY_ROOT / build_folders.TEST_RUNS_NAME
        build_folders.make_test_runs_parent(parent)
        build_folders.sweep_temporary_build_folders(parent, wait=False, root=MEMORY_ROOT)
        with test_run_folder(PreparedTestRunsParent(parent)):
            yield
