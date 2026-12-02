"""Isolate account stop tests from the live process table."""
from __future__ import annotations

import os
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from scripts.production import codex_hard_stop


def write_process(root: Path, pid: int, parent: int, command: bytes, environment: bytes, *,
                  executable: str = "") -> Path:
    entry = root / str(pid)
    entry.mkdir()
    _ = (entry / "stat").write_text(f"{pid} (fixture tool) S {parent}" + " 0" * 17 + f" {pid}\n")
    _ = (entry / "status").write_text(f"PPid:\t{parent}\n")
    _ = (entry / "cmdline").write_bytes(command + b"\0")
    (entry / "exe").symlink_to(executable or os.fsdecode(command.split(b"\0")[0]))
    (entry / "root").symlink_to("/", target_is_directory=True)
    environ = entry / "environ"
    _ = environ.write_bytes(environment + b"\0")
    return environ


def _fixture_home(process_root: Path, home: bytes) -> codex_hard_stop.AccountDirectory:
    return codex_hard_stop.AccountDirectory.from_stat(
        (process_root / Path(os.fsdecode(home)).relative_to("/")).stat())


@contextmanager
def isolated_hard_stop() -> Generator[Path]:
    """Use a private process table and refuse real pidfd access."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        with (mock.patch.object(codex_hard_stop, "supported", return_value=True),
              mock.patch.object(codex_hard_stop, "proc_root", return_value=root),
              mock.patch.object(codex_hard_stop, "pin_process", side_effect=AssertionError("unexpected pidfd access"))):
            if sys.platform == "linux":
                yield root
            else:
                with mock.patch.object(codex_hard_stop, "_process_home", side_effect=_fixture_home):
                    yield root
