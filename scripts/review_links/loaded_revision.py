"""Report the commit that the page server loaded at startup."""

import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from scripts.buildlog.repository import checkout_git_environment


@dataclass(frozen=True)
class GitFailure:
    reason: str


@dataclass(frozen=True)
class LoadedRevision:
    commit: str | GitFailure
    started: str

    def response(self, files_changed: bool) -> dict[str, object]:
        return {
            "revision": self.commit if isinstance(self.commit, str) else None,
            "reason": self.commit.reason if isinstance(self.commit, GitFailure) else "",
            "started": self.started,
            "files_changed": files_changed,
        }


def read(checkout: Path, started_ns: int) -> LoadedRevision:
    started = datetime.fromtimestamp(started_ns / 1_000_000_000, UTC).isoformat()
    try:
        result = subprocess.run(
            ["git", "--git-dir", str(checkout / ".git"), "rev-parse", "--verify", "HEAD^{commit}"],
            env=checkout_git_environment(), capture_output=True, text=True, errors="replace", timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return LoadedRevision(GitFailure(str(error)), started)
    if result.returncode:
        reason = result.stderr.strip() or f"Git exited with status {result.returncode}."
        return LoadedRevision(GitFailure(reason), started)
    return LoadedRevision(result.stdout.strip(), started)
