"""Configure disposable Git fixtures and commit changes with one synthetic identity."""
from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from scripts.lib.test_hang_guard import TEST_HANG_GUARD_SECS

_FIXTURE_NAME = "Test"
_FIXTURE_EMAIL = "test@example.invalid"

# The test runner stops detached Git maintenance with these variables (module_run.private_run_roots).
# A fixture environment that drops the GIT_ variables adds them again.
NO_DETACHED_MAINTENANCE: Final = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "maintenance.auto",
                                  "GIT_CONFIG_VALUE_0": "false"}


def write_fixture_git_config(directory: Path) -> Path:
    """Write a private Git configuration and return its path."""
    # Disable detached maintenance so Git cannot remove objects during snapshot copies,
    # or write in .git/objects while a fixture folder is removed.
    path = directory / "git-config"
    _ = path.write_text(
        f"[user]\n\tname = {_FIXTURE_NAME}\n\temail = {_FIXTURE_EMAIL}\n"
        + "[maintenance]\n\tauto = false\n",
        encoding="utf-8",
    )
    return path


def fixture_git_environment(directory: Path) -> dict[str, str]:
    """Give fixture commands a private Git configuration and repository lookup."""
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    return {**environment, "GIT_CONFIG_GLOBAL": str(write_fixture_git_config(directory)),
            "GIT_CONFIG_NOSYSTEM": "1"}


def commit_repository(repository: Path, message: str, *paths: str, allow_empty: bool = False,
                      env: Mapping[str, str] | None = None) -> str:
    """Stage selected paths (all by default), commit, and return the new HEAD."""
    # A commit starts detached maintenance, which writes in .git/objects after the commit returns.
    # A fixture folder removal at that time fails, so the commit starts no maintenance.
    for arguments in (
        ["add", "--", *(paths or (".",))],
        ["-c", f"user.name={_FIXTURE_NAME}", "-c", f"user.email={_FIXTURE_EMAIL}",
         "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false",
         "commit", *(["--allow-empty"] if allow_empty else []), "-qm", message],
    ):
        _ = subprocess.run(["git", "-C", str(repository), *arguments], check=True,
                           capture_output=True, timeout=TEST_HANG_GUARD_SECS, env=env)
    return subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"],
                                   text=True, timeout=TEST_HANG_GUARD_SECS, env=env).strip()
