"""Find the shared showrunner state root."""
import os
from pathlib import Path
from typing import NotRequired, TypedDict


STATE_ROOT_ENV = "SHOWRUNNER_STATE_DIR"


def state_root() -> Path:
    """Return the shared root for records owned by staff."""
    return Path(os.environ.get(STATE_ROOT_ENV) or Path.home() / ".local/state/showrunner")


class Showrunner(TypedDict):
    """A staff showrunner with its timer and current session data."""

    # The current staff name. Empty while the session is not running.
    session: str
    # Where a message reaches it now. Empty while it is not running.
    socket: str
    address: NotRequired[str]
    # The production name comes from the showrunner staff row.
    name: str
    # The user's zone setting.
    zone: str
    # The production doc. The staff rows whose parent is this showrunner are its units.
    doc: str
