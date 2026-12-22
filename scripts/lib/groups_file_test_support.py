"""Protect the login user's groups file from test writes."""

import os
from pathlib import Path
from pwd import getpwuid


_GROUPS_FILE = Path(".local/state/accounts/groups.json")


def checked_groups_file(path: Path) -> Path:
    """Refuse the live groups file before a fixture writes it."""
    live = Path(getpwuid(os.getuid()).pw_dir) / _GROUPS_FILE
    if path.resolve() == live.resolve():
        raise AssertionError(f"test fixture cannot write the live groups file: {path}")
    return path


def fixture_groups_file(home: Path) -> Path:
    """Get the groups file for the private fixture home."""
    if not home.is_absolute():
        raise AssertionError(f"test fixture needs an absolute home: {home}")
    return checked_groups_file(home / _GROUPS_FILE)
