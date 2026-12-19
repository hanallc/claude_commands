"""Give a test process a nightly service cgroup."""

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
from unittest import mock

from scripts.lib import process_stop


@contextmanager
def nightly_cgroup() -> Generator[None]:
    with mock.patch.object(process_stop, "cgroup_path", return_value=Path("/fixture/claude-nightly.service")):
        yield


@contextmanager
def nightly_gate() -> Generator[None]:
    with nightly_cgroup(), mock.patch.dict(os.environ, COPIES_RUN_PID=str(os.getpid())):
        yield
