"""Use a private cgroup tree and systemctl for agent launch tests."""

from collections.abc import Generator
from contextlib import contextmanager
import os
from pathlib import Path
import shlex
import sys
from unittest.mock import patch

from scripts.lib import agent_scope, process_stop


def split_scope_preamble(line: str) -> tuple[str, str]:
    """Separate the optional scope command from a command typed in a pane."""
    preamble, separator, command = line.partition(" || :; ")
    if separator and shlex.split(preamble)[-1:] == ["apply-current"]:
        return preamble, command
    return "", line


@contextmanager
def fake_current_scope(root: Path, unit: str, *, high: str = "6442450944",
                       refused: bool = False, conf_dir: Path | None = None) -> Generator[Path]:
    """Run the scope update with one current scope and one neighboring scope."""
    slice_path = "/user.slice/app-agents.slice"
    for name, value in ((unit, high), ("neighbor.scope", "6442450944")):
        scope = root / slice_path.lstrip("/") / name
        scope.mkdir(parents=True)
        _ = (scope / "memory.high").write_text(value + "\n")
    proc = root / "proc" / str(os.getpid())
    proc.mkdir(parents=True)
    _ = (proc / "cgroup").write_text(f"0::{slice_path}/{unit}\n")
    settings = conf_dir or root
    if conf_dir is None:
        _ = (root / "codex_daemon.conf").write_text(
            "agents_slice=app-agents.slice\n"
            + "# range: 0..\nagent_memory.high_gib=10\n"
            + "# range: 0..\nagent_memory.max_gib=10\n"
            + "# range: 0..\nagent_memory.swap_max_gib=2\n")
    updates = root / "updates"
    control = root / "systemctl"
    _ = control.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$SCOPE_UPDATES"\n'
        + ('printf "first line\\nrefused the update\\n" >&2\nexit 1\n' if refused else "exit 0\n"))
    control.chmod(0o755)
    with (patch.dict(os.environ, {"CONF_DIR": str(settings), "PATH": f"{root}{os.pathsep}{os.environ['PATH']}",
                                 "SCOPE_UPDATES": str(updates)}),
          patch.object(sys, "platform", "linux"),
          patch.object(process_stop, "PROC", proc.parent),
          patch.object(process_stop, "SYSTEM_CGROUP_ROOT", root)):
        yield updates


def run_scope_preamble(line: str) -> None:
    """Check the launcher path and run the scope command against the fixture."""
    preamble, _ = split_scope_preamble(line)
    helper = Path(agent_scope.__file__).resolve()
    assert shlex.split(preamble) == [str(helper.with_name("py")), str(helper), "apply-current"]
    assert agent_scope.main(["apply-current"]) == 0
