"""Run list_copy.py on one small store in a child process, so that a test can stop it."""
from __future__ import annotations

import os
import signal
import sys
from collections.abc import Generator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from unittest.mock import patch

from scripts.list_copy import box, list_copy, manifest

KILLED = "killed"


def command(store: Path, bases: Path, *program: str) -> list[str]:
    """Run the program in the box. The program KILLED ends the run with a hard stop while its copy exists."""
    return [sys.executable, "-m", "scripts.list_copy.list_copy_test_support", str(store), str(bases), *program]


@contextmanager
def killed_copy(settings: manifest.CopySettings, *, code: Path, new_base: bool) -> Generator[box.SealedCopy]:
    with box.fresh_copy(settings, code=code, with_library=False, new_base=new_base) as copy:
        print(copy.folder, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
        yield copy


def main(source: str, bases: str, *program: str) -> int:
    store = manifest.Store("example", Path(source))
    settings = manifest.CopySettings("", 5, (store,), base=manifest.BaseSettings(Path(bases), 60, (store,)))
    copy = killed_copy if program == (KILLED,) else partial(box.fresh_copy, with_library=False)
    with patch.object(manifest, "read", return_value=settings), patch.object(list_copy, "fresh_copy", new=copy):
        return list_copy.main(["run", "--", *program])


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
