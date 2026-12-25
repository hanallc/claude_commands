"""Run one program on a closed copy of a unit run and a repository.

`closed_copy.py --session-dir <run> --repo <repository> -- <program> [argument ...]` gives the program each real path,
but a write to the run and its phase folders, the shared Git folder or the state folder goes to a layer that ends with the program.
Each other place is read only, except an empty /tmp. The program has no network.
It reaches no socket of /run, /tmp, the pane sessions, the Claude and Codex apps or the Nix daemon: these folders are empty.
A socket in a different folder stays reachable, because a read-only file system does not close it.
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

from scripts.herdr import pane_reader
from scripts.lib import git_files, session_folder

STATE = Path(".local/state")
SYSTEM = Path("/run/current-system")
# These programs select the folders of their sockets themselves. The folders of the apps are in the home folder.
APP_SOCKETS = (Path(".claude/remote/run"), Path(".chatgpt-app/codex/ipc"))
NIX_SOCKETS = Path("/nix/var/nix/daemon-socket")


def socket_folders() -> list[Path]:
    """Give the folders outside /run and /tmp that hold a live socket. The program sees each one empty."""
    folders = (pane_reader.session_socket("default").parent, *(Path.home() / place for place in APP_SOCKETS), NIX_SOCKETS)
    return [folder.resolve() for folder in folders if folder.is_dir()]


def command(session: Path, repository: Path, program: Sequence[str]) -> list[str]:
    """Give the bwrap command that runs the program with throw-away layers over the three folders."""
    layers = [session_folder.copy_layer(session.resolve(strict=True)), git_files.at(repository).common_dir.resolve(strict=True),
              (Path.home() / STATE).resolve(strict=True)]
    binds = ["--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/dev/shm", "--tmpfs", "/tmp",
             "--tmpfs", "/run"]
    if SYSTEM.is_symlink():
        binds.extend(("--symlink", os.readlink(SYSTEM), str(SYSTEM)))
    for folder in layers:
        binds.extend(("--overlay-src", str(folder), "--tmp-overlay", str(folder)))
    for folder in socket_folders():
        binds.extend(("--tmpfs", str(folder)))
    return ["bwrap", *binds, "--unshare-net", "--unshare-pid", "--die-with-parent", "--new-session", "--chdir", os.getcwd(), "--", *program]


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    _ = parser.add_argument("--session-dir", type=Path, required=True,
                            help="the run folder; the program can change it and its phase folders")
    _ = parser.add_argument("--repo", type=Path, required=True, help="a worktree of the repository that the program can change")
    _ = parser.add_argument("program", nargs="+", help="the program and its arguments")
    options = parser.parse_args(arguments)
    return subprocess.run(command(cast(Path, options.session_dir), cast(Path, options.repo),
                                  cast(list[str], options.program)), check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
