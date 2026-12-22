"""Run one program on a closed copy of a unit run and a repository.

`closed_copy.py --session-dir <run> --repo <repository> -- <program> [argument ...]` gives the program each real path,
but a write to the run folder, the shared Git folder or the state folder goes to a layer that ends with the program.
Each other place is read only, except an empty /tmp. The program has no network and no socket of the user session.
A probe of phase or berth state runs only through this command, so it cannot change a live run (List 6018).
`list_copy.py` holds only the List stores, and it copies them. The Git folder of a large repository is too large for a copy.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from scripts.lib import git_files

STATE = Path(".local/state")


def command(session: Path, repository: Path, program: Sequence[str]) -> list[str]:
    """Give the bwrap command that runs the program with throw-away layers over the three folders."""
    layers = [session.resolve(strict=True), git_files.at(repository).common_dir.resolve(strict=True),
              (Path.home() / STATE).resolve(strict=True)]
    binds = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/dev/shm", "--tmpfs", "/tmp",
             "--tmpfs", "/run/user"]
    for folder in layers:
        binds.extend(("--overlay-src", str(folder), "--tmp-overlay", str(folder)))
    return ["bwrap", *binds, "--unshare-net", "--unshare-pid", "--die-with-parent", "--chdir", os.getcwd(), "--", *program]


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--session-dir", type=Path, required=True, help="the run folder that the program can change")
    _ = parser.add_argument("--repo", type=Path, required=True, help="a worktree of the repository that the program can change")
    _ = parser.add_argument("program", nargs="+", help="the program and its arguments")
    options = parser.parse_args(arguments)
    return subprocess.run(command(cast(Path, options.session_dir), cast(Path, options.repo),
                                  cast(list[str], options.program)), check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
