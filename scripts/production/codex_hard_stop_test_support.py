"""Isolate account stop tests from the live process table."""
from __future__ import annotations

import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts.production import codex_hard_stop


@contextmanager
def isolated_hard_stop() -> Generator[Path]:
    """Use a private process table and refuse real pidfd access."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with (mock.patch.object(codex_hard_stop, "supported", return_value=True),
              mock.patch.object(codex_hard_stop, "proc_root", return_value=root),
              mock.patch.object(codex_hard_stop, "pin_process", side_effect=AssertionError("unexpected pidfd access"))):
            yield root
