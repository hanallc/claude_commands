"""Provide private Linux process files to foreground fixtures."""

import os
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from scripts.herdr.fake_herdr import write_argv as write_argv
from scripts.herdr.fake_herdr import write_reply_argv as write_reply_argv


@contextmanager
def process_table(root: Path, reply: Mapping[str, object]) -> Generator[None]:
    """Install the process files for a fake pane response."""
    write_reply_argv(root, reply, only_missing=True)
    with patch.dict(os.environ, {"HERDR_PROC": str(root)}):
        yield
