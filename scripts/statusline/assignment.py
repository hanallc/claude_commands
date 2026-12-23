"""Make the shared file of the status line: the Codex account labels (List 5965).

statusline.sh starts this program when the file is old. The program also starts the comparison refresh.
"""
from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import signal
import time
from contextlib import suppress
from pathlib import Path
from typing import TypedDict, cast

from scripts.lib import atomic_file, file_lock

# The Codex footer names its account home here.
CODEX_HOME_VARIABLE = "STATUSLINE_CODEX_HOME"
# A read that hangs ends after this time and releases the lock.
READ_LIMIT_SECONDS = 30
CLAIM_NAMES = "claim-*"
# statusline.sh writes the session id of each Herdr pane here. A live pane writes a removed file again.
PANES_FOLDER = "panes"
PANE_FILE_SECONDS = 24 * 3600


class SharedRows(TypedDict):
    at: float
    # A Claude line starts no read before this time.
    comparison_due: float
    codex_accounts: dict[str, str]


def refresh_comparison() -> float:
    """Start one comparison when the cache is due or expires during the read. Else give the time when it is due."""
    from scripts.lib import conf
    from scripts.statusline import rebuild_row

    config = conf.path(rebuild_row.DEFAULT_CONFIG)
    answer = rebuild_row.read_comparison_cache(config, time.time)
    if answer.refresh_due or 0 < answer.comparison_deadline <= time.time():
        _ = rebuild_row.start_refresh(config)
        return 0.0
    return float(answer.comparison_deadline)


def _login_unreadable(home: Path) -> bool:
    """Tell whether the home has a login file that this read cannot use. A home with no file is signed out."""
    try:
        _ = cast(object, json.loads((home / "auth.json").read_text(encoding="utf-8")))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    return False


def codex_accounts(saved: dict[str, str]) -> dict[str, str]:
    """Give the account label of each Codex home. A home that this read cannot use keeps its saved label.

    A home with no label has an empty text, so that its footer does not start a read at each draw.

    A home outside ~/.codex* comes from the footer that uses it, and stays while its folder exists.
    """
    homes = {home for home in (*map(str, Path.home().glob(".codex*")), *saved) if Path(home).is_dir()}
    # The footer finds its label with the exact text of the variable.
    if named := os.environ.get(CODEX_HOME_VARIABLE, ""):
        homes.add(named)
    if not homes:
        return {}
    from scripts.whoami.agent_accounts import codex_home_role_label

    labels: dict[str, str] = {}
    for home in sorted(homes):
        labels[home] = saved.get(home, "")
        if not labels[home] or not _login_unreadable(Path(home)):
            with suppress(OSError, ValueError):
                labels[home] = codex_home_role_label(Path(home))
    return labels


def _saved_rows(target: Path) -> SharedRows:
    """Give the last rows. A missing or damaged file gives rows of time 0 with no labels."""
    try:
        rows = cast(object, json.loads(target.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        rows = None
    fields = cast(dict[str, object], rows) if isinstance(rows, dict) else {}
    at, accounts = fields.get("at"), fields.get("codex_accounts")
    labels = cast(dict[str, object], accounts) if isinstance(accounts, dict) else {}
    return SharedRows(at=at if isinstance(at, float) else 0.0, comparison_due=0.0,
                      codex_accounts={home: label for home, label in labels.items() if isinstance(label, str)})


def _remove_old_pane_files(folder: Path) -> None:
    limit = time.time() - PANE_FILE_SECONDS
    for path in folder.glob("*"):
        with suppress(OSError):
            if path.stat().st_mtime < limit:
                path.unlink()


def _write_private(target: Path, text: str) -> None:
    """Publish a file that only its owner can read."""
    before = os.umask(0o077)
    try:
        atomic_file.atomic_sample(target, text)
    finally:
        _ = os.umask(before)


def make_shared_rows(target: Path) -> None:
    """Read the sources once and publish the rows, unless another process did so after this call."""
    asked = time.time()
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock.exclusive(target.with_suffix(".lock")):
        saved = _saved_rows(target)
        if asked <= saved["at"] <= time.time():
            return
        # A claim that appears during this read belongs to the next read.
        claims = list(target.parent.glob(CLAIM_NAMES))
        at = time.time()
        comparison_due = 0.0
        # A comparison failure must leave the account labels available.
        with suppress(Exception):
            comparison_due = refresh_comparison()
        _write_private(target, json.dumps(SharedRows(at=at, comparison_due=comparison_due,
                                                     codex_accounts=codex_accounts(saved["codex_accounts"]))))
        for claim in claims:
            claim.unlink(missing_ok=True)
        _remove_old_pane_files(target.parent / PANES_FOLDER)


def main() -> None:
    _ = signal.alarm(READ_LIMIT_SECONDS)
    make_shared_rows(Path(os.environ["STATUSLINE_SHARED_ROWS"]))


if __name__ == "__main__":
    main()
