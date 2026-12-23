"""Create private Git repositories for the ticket release cases."""

from pathlib import Path
import shutil
import subprocess


def setup_repositories(names: tuple[str, ...], repo: Path, tree: Path, unit: str, integration: Path) -> None:
    for name in names:
        _ = subprocess.run(["git", "clone", "-q", "--shared", f"{name}.git", f"rust/{name}"], check=True)
    _ = shutil.copy("doc", repo / "docs/cargo-port/cargo-liner-production-live.md")
    for path, branch in ((tree, unit), (integration, "cargo-liner-merges-integration")):
        _ = subprocess.run(["git", "worktree", "add", "-q", "-b", branch, str(path.resolve()), "origin/" + branch],
                           cwd=repo, check=True)
