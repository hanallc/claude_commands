"""Find the shared showrunner state root."""
import os
from pathlib import Path
import pwd
from typing import NotRequired, TypedDict

from scripts.lib.testing_marker import active_test_run_folder


STATE_ROOT_ENV = "SHOWRUNNER_STATE_DIR"


def _is_login_home(home: Path) -> bool:
    return home.resolve() == Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()


def state_root() -> Path:
    """Return the shared root for records owned by staff."""
    if root := os.environ.get(STATE_ROOT_ENV):
        return Path(root)
    home = Path.home()
    run = active_test_run_folder()
    if run is not None and _is_login_home(home):
        return run / "showrunner-state"
    return home / ".local/state/showrunner"


def record_scope() -> Path | None:
    """Keep records inside the test run or its separate private state folder."""
    run = active_test_run_folder()
    if run is not None:
        scope = run.resolve()
        if not os.environ.get(STATE_ROOT_ENV):
            home = Path.home().resolve()
            if not home.is_relative_to(scope) and not _is_login_home(home):
                return home / ".local/state/showrunner"
        return scope
    if os.environ.get(STATE_ROOT_ENV):
        root = state_root().resolve()
        if root != (Path.home() / ".local/state/showrunner").resolve():
            return root
    return None


def on_record_copy() -> bool:
    """Tell if this program uses a copy of the records outside a test run. A copy can hold real addresses."""
    return active_test_run_folder() is None and record_scope() is not None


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
