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


class SharedRows(TypedDict):
    at: float
    codex_accounts: dict[str, str]


def refresh_comparison() -> None:
    """Start one comparison when the cache is due or expires during the read."""
    from scripts.lib import conf
    from scripts.statusline import rebuild_row

    config = conf.path(rebuild_row.DEFAULT_CONFIG)
    answer = rebuild_row.read_comparison_cache(config, time.time)
    if answer.refresh_due or 0 < answer.comparison_deadline <= time.time():
        _ = rebuild_row.start_refresh(config)


def codex_accounts() -> dict[str, str]:
    """Give the account label of each Codex home."""
    homes = [home for home in sorted(Path.home().glob(".codex*")) if home.is_dir()]
    if named := os.environ.get(CODEX_HOME_VARIABLE, ""):
        homes.append(Path(named))
    if not homes:
        return {}
    from scripts.whoami.agent_accounts import codex_home_role_label

    labels: dict[str, str] = {}
    for home in homes:
        with suppress(OSError, ValueError):
            labels[str(home)] = codex_home_role_label(home)
    return labels


def _made_since(target: Path, asked: float) -> bool:
    try:
        made = cast(dict[str, object], json.loads(target.read_text(encoding="utf-8")))["at"]
        return isinstance(made, float) and asked <= made <= time.time()
    except (OSError, ValueError, KeyError, TypeError):
        return False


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
        if _made_since(target, asked):
            return
        # A claim that appears during this read belongs to the next read.
        claims = list(target.parent.glob(CLAIM_NAMES))
        at = time.time()
        # A comparison failure must leave the account labels available.
        with suppress(Exception):
            refresh_comparison()
        _write_private(target, json.dumps(SharedRows(at=at, codex_accounts=codex_accounts())))
        for claim in claims:
            claim.unlink(missing_ok=True)


def main() -> None:
    _ = signal.alarm(READ_LIMIT_SECONDS)
    make_shared_rows(Path(os.environ["STATUSLINE_SHARED_ROWS"]))


if __name__ == "__main__":
    main()
