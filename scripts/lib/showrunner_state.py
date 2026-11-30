"""Find the shared showrunner state root."""
import os
from pathlib import Path


STATE_ROOT_ENV = "SHOWRUNNER_STATE_DIR"


def state_root() -> Path:
    """Return the shared root for records owned by staff."""
    return Path(os.environ.get(STATE_ROOT_ENV) or Path.home() / ".local/state/showrunner")
