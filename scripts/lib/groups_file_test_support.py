"""Protect the login user's groups file from test writes."""

import os
from pathlib import Path
from pwd import getpwuid


def checked_groups_file(path: Path) -> Path:
    """Refuse the live groups file before a fixture writes it."""
    live = Path(getpwuid(os.getuid()).pw_dir) / ".local/state/accounts/groups.json"
    if path.resolve() == live.resolve():
        raise AssertionError(f"test fixture cannot write the live groups file: {path}")
    return path
