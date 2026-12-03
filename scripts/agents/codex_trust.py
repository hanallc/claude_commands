"""Open Codex in its launch folder and pass trust for this process."""
import json
from pathlib import Path
from typing import Literal

from scripts.lib import git_files


def _trusted_folders(folder: Path) -> tuple[Path, ...]:
    try:
        checkout = git_files.locate(folder)
    except git_files.GitFilesError:
        return (folder,)
    repository_root = checkout.common_dir.parent
    if checkout.git_dir == checkout.common_dir or repository_root == folder:
        return (folder,)
    return folder, repository_root


def trust_arguments(kind: Literal["claude", "codex"], folder: str, arguments: list[str]) -> list[str]:
    if kind == "claude":
        return arguments
    # -C sets the launch folder for a resume after a move.
    launch_folder = Path(folder).resolve()
    # TOML requires an escape for DEL in a quoted key.
    keys = (json.dumps(str(path), ensure_ascii=False).replace("\x7f", r"\u007f")
            for path in _trusted_folders(launch_folder))
    projects = ",".join(key + '={trust_level="trusted"}' for key in keys)
    return ["-C", str(launch_folder), "-c", "projects={" + projects + "}", *arguments]
