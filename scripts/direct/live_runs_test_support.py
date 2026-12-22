"""Keep the reservation tests and their children out of the live unit runs."""
from __future__ import annotations

import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from scripts.lib import session_folder
from scripts.lib.python_startup.message_guard_test_support import protect_fixture


@contextmanager
def refuse_live_runs() -> Generator[None]:
    """Refuse a write to each run folder of the session root (List 6018).

    A unit keeps the temporary folder of its tests in its own run folder. In that run, only the phase folders refuse a write.
    """
    root, temporary = session_folder.configured_root(), Path(tempfile.gettempdir()).resolve()
    runs = [folder.resolve() for pattern in (f"*/{session_folder.UNIT}", f"*/{session_folder.RUN}/*")
            for folder in root.glob(pattern)]
    with protect_fixture(*(str(run / "phases" if temporary.is_relative_to(run) else run) for run in runs)):
        yield
