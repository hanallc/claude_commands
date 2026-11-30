"""Find an agent executable without loading its launch shell, and recognize a running agent."""
from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal


_LAUNCHER_DIRECTORY = Path(__file__).resolve().parents[1] / "accounts" / "bin"


def _is_launcher(program: Path) -> bool:
    try:
        if program.resolve().is_relative_to(_LAUNCHER_DIRECTORY):
            return True
        with program.open("rb") as source:
            if source.read(2) == b"#!":
                script = source.read()
                return any(marker in script for marker in (b"nix_env.py", b"lib.nix_env", b"accounts.py", b"scripts.accounts.accounts"))
    except OSError:
        # An executable does not need read permission to run.
        pass
    return False


def resolve_program(tool: Literal["claude", "codex"], *, environment: Mapping[str, str] = os.environ,
                    override: str = "") -> str:
    """Find the agent executable and reject launcher overrides."""
    path = environment.get("PATH", os.defpath)
    if override:
        found = shutil.which(override, path=path or os.curdir)
        if found is None:
            raise PermissionError(f"{tool.upper()}_BIN is not executable: {override}")
        program = Path(found).absolute()
        if _is_launcher(program):
            raise PermissionError(f"{tool.upper()}_BIN points to a launcher: {program}")
        return str(program)
    installed = Path.home() / ".local" / "bin" / tool
    directories = path.split(os.pathsep)
    for directory in [*directories, str(installed.parent)]:
        found = shutil.which(tool, path=directory or os.curdir)
        if not found:
            continue
        program = Path(found)
        if not _is_launcher(program):
            return str(program.absolute())
    raise FileNotFoundError(f"{tool} program not found (looked in PATH and {installed})")


def is_agent_process(arguments: Sequence[str], kind: str) -> bool:
    """The argv is a `kind` agent process, native or through node."""
    if not arguments:
        return False
    executable = Path(arguments[0]).name
    if executable == kind:
        return True
    # The npm installations run a specific script through node, not a bare executable.
    script = arguments[1] if len(arguments) > 1 else ""
    return executable in {"node", "nodejs"} and (
        kind == "claude" and script.endswith("/@anthropic-ai/claude-code/cli.js")
        or kind == "codex" and script.endswith("/@openai/codex/bin/codex.js")
    )


def is_claude_process(arguments: Sequence[str]) -> bool:
    """The argv is a Claude Code process, native or through node."""
    return is_agent_process(arguments, "claude")


def is_codex_process(arguments: Sequence[str]) -> bool:
    """The argv is a Codex process, native or through node."""
    return is_agent_process(arguments, "codex")


def _main(arguments: list[str]) -> int:
    if len(arguments) != 1 or arguments[0] not in ("claude", "codex"):
        print("usage: agent_program.py <claude|codex>", file=sys.stderr)
        return 2
    tool = "claude" if arguments[0] == "claude" else "codex"
    try:
        print(resolve_program(tool))
    except FileNotFoundError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
