"""Find the shared showrunner state root."""
import os
from pathlib import Path
from typing import NotRequired, TypedDict

from scripts.lib.testing_marker import active_test_run_folder


STATE_ROOT_ENV = "SHOWRUNNER_STATE_DIR"


def state_root() -> Path:
    """Return the shared root for records owned by staff."""
    if root := os.environ.get(STATE_ROOT_ENV):
        return Path(root)
    run = active_test_run_folder()
    return run / "showrunner-state" if run else Path.home() / ".local/state/showrunner"


def record_scope() -> Path | None:
    """Keep records inside the test run, or inside a private state folder without a runner."""
    run = active_test_run_folder()
    if run is not None:
        return run.resolve()
    if os.environ.get(STATE_ROOT_ENV):
        root = state_root().resolve()
        if root != (Path.home() / ".local/state/showrunner").resolve():
            return root
    return None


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
