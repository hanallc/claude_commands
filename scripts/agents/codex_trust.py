"""Open Codex in its launch folder and pass trust for this process."""
import json
import os
import subprocess
from pathlib import Path
from typing import Literal

from scripts.lib import git_files


def _trusted_folders(folder: Path) -> tuple[Path, ...]:
    try:
        checkout = git_files.locate(folder)
        main_folder = checkout.common_dir.parent
        if checkout.git_dir == checkout.common_dir or main_folder == folder:
            return (folder,)
        main_checkout = git_files.locate(main_folder)
        if main_checkout.toplevel != main_folder or main_checkout.git_dir != checkout.common_dir:
            return (folder,)
        environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
        result = subprocess.run(
            ["git", "-C", str(main_folder), "rev-parse", "--show-toplevel"],
            env=environment, stdin=subprocess.DEVNULL, capture_output=True, check=False, timeout=10,
        )
        if result.returncode != 0:
            return (folder,)
        reported = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
        if not reported.is_absolute() or reported.resolve(strict=True) != main_folder:
            return (folder,)
    except (git_files.GitFilesError, OSError, subprocess.TimeoutExpired):
        return (folder,)
    return folder, main_folder


def trust_config(folder: Path) -> str:
    """Build the trust setting for the resolved launch folder."""
    # TOML requires an escape for DEL in a quoted key.
    keys = (json.dumps(str(path), ensure_ascii=False).replace("\x7f", r"\u007f")
            for path in _trusted_folders(folder))
    projects = ",".join(key + '={trust_level="trusted"}' for key in keys)
    return "projects={" + projects + "}"


def trust_arguments(kind: Literal["claude", "codex"], folder: str, arguments: list[str]) -> list[str]:
    if kind == "claude":
        return arguments
    # -C sets the launch folder for a resume after a move.
    launch_folder = Path(folder).resolve()
    return ["-C", str(launch_folder), "-c", trust_config(launch_folder), *arguments]
