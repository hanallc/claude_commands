"""Select the List that the page server can show during a stop."""
from __future__ import annotations

import sys
from pathlib import Path
from threading import Lock

from scripts.list_stop import admission
from scripts.list_stop.admission import StopState
from scripts.production import record_store


_BACKUP_STATES = {StopState.CHANGING, StopState.CHECKING, StopState.SWITCHED, StopState.RESTORING}
_views: dict[tuple[Path, record_store.FileStamp], record_store.ListView] = {}
_lock = Lock()


def current() -> record_store.ListView:
    """Watch the state file even before the first stop creates it."""
    path = record_store.state_root() / admission.STATE_FILE
    sys.audit("review_links.source", path)
    with _lock:
        key = path, record_store.file_stamp(path)
        if key not in _views:
            record = admission.read()
            view = record_store.ListView()
            if record and record.state in _BACKUP_STATES:
                view = record_store.ListView(backup=record.backup / "list")
            elif record and record.state is StopState.RELEASED:
                view = record_store.ListView(released=record.backup)
            _views.clear()
            _views[key] = view
        return _views[key]
