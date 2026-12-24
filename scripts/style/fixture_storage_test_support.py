"""Keep style fixtures away from the build disk; another build can hold each write there for seconds."""
from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
import tempfile

from scripts.lib import build_folders
from scripts.lib.fsync_test_support import disk_syncs_skipped
from scripts.lib.testing_folders import PreparedTestRunsParent, test_run_folder


@contextmanager
def fast_fixture_storage() -> Generator[None]:
    """Put new temporary folders below the gate's root, which is in memory on Linux, and skip disk syncs.

    A child program still syncs its files, but a sync in memory costs no time.
    A machine without that root keeps the run's own folder. The next run removes the folder of a stopped run.
    """
    root = build_folders.configured_gate_root()
    with disk_syncs_skipped():
        if not root.is_dir() or Path(tempfile.gettempdir()).resolve().is_relative_to(root.resolve()):
            yield
            return
        parent = root / build_folders.TEST_RUNS_NAME
        build_folders.make_test_runs_parent(parent)
        build_folders.sweep_temporary_build_folders(parent, wait=False, root=root)
        with test_run_folder(PreparedTestRunsParent(parent)):
            yield
