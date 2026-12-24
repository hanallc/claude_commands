#!/usr/bin/env python3
"""Install the repository's messaging instructions in Codex AGENTS.md.

codex/AGENTS-messaging.md supplies the generated messaging block and its registered phone paths.
That source requires a filed question and --question for decision.choices.
After editing either, run this installer once here and once with --machine mac.
Use --codex-home for a private account.
"""

from __future__ import annotations

import argparse
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import cast
from uuid import uuid4

BEGIN_MARKER = b"<!-- claude-messaging: begin -->"
END_MARKER = b"<!-- claude-messaging: end -->"


def install_agents(agents_file: Path, text: bytes) -> bool:
    """Replace only the marked block, preserving every byte outside it."""
    try:
        previous = agents_file.read_bytes()
    except FileNotFoundError:
        previous = b""
    block = BEGIN_MARKER + b"\n" + text
    if not block.endswith(b"\n"):
        block += b"\n"
    block += END_MARKER
    if BEGIN_MARKER not in previous and END_MARKER not in previous:
        separator = b"\n" if previous and not previous.endswith(b"\n") else b""
        updated = previous + separator + block + b"\n"
    else:
        if previous.count(BEGIN_MARKER) != 1 or previous.count(END_MARKER) != 1:
            raise ValueError("AGENTS.md must have exactly one begin marker and one end marker")
        start = previous.index(BEGIN_MARKER)
        end = previous.index(END_MARKER)
        if end < start:
            raise ValueError("AGENTS.md messaging end marker precedes its begin marker")
        updated = previous[:start] + block + previous[end + len(END_MARKER):]
    if updated == previous:
        return False
    agents_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = agents_file.with_name(f".{agents_file.name}.{uuid4().hex}.tmp")
    output = temporary.open("xb")
    try:
        with output:
            _ = output.write(updated)
        try:
            permissions = stat.S_IMODE(agents_file.stat().st_mode)
        except FileNotFoundError:
            pass
        else:
            temporary.chmod(permissions)
        os.replace(temporary, agents_file)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def install_remote(host: str, text: bytes, arguments: list[str]) -> int:
    """Run the same installer on the host without needing a remote checkout."""
    # The host runs this file as text, so only this function can import from the checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from scripts.lib import peer_reach

    source = Path(__file__).read_text(encoding="utf-8")
    command = ('"$HOME/.claude/scripts/lib/py" -c ' + shlex.quote(source)
               + " " + shlex.join(["--from-stdin", *arguments]))
    try:
        done = peer_reach.confirmed_process(host, ("ssh", "-o", "BatchMode=yes", host), command, lambda argv: subprocess.run(
            argv, input=text.decode("utf-8"), capture_output=True, encoding="utf-8", timeout=20, check=False))
    except (OSError, subprocess.TimeoutExpired) as error:
        print(f"install_codex_agents.py: ssh {host}: {error}", file=sys.stderr)
        return 1
    print(done.stdout, end="")
    print(done.stderr, end="", file=sys.stderr)
    return 0 if done.returncode == 0 else 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--machine", help="install on this SSH host instead")
    destination = parser.add_mutually_exclusive_group()
    _ = destination.add_argument("--agents-file", type=Path, help="target file (default: ~/.codex/AGENTS.md)")
    _ = destination.add_argument("--codex-home", type=Path, help="private Codex account home")
    _ = parser.add_argument("--from-stdin", action="store_true", help=argparse.SUPPRESS)
    options = parser.parse_args(argv)
    host = cast(str | None, options.machine)
    agents_file = cast(Path | None, options.agents_file)
    account = cast(Path | None, options.codex_home)
    from_stdin = cast(bool, options.from_stdin)
    if host is not None and from_stdin:
        parser.error("--from-stdin cannot be used with --machine")
    try:
        text = (sys.stdin.buffer.read() if from_stdin else
                (Path(__file__).resolve().parents[2] / "codex" / "AGENTS-messaging.md").read_bytes())
        if host is not None:
            arguments: list[str] = []
            if agents_file is not None:
                arguments = ["--agents-file", str(agents_file)]
            if account is not None:
                arguments = ["--codex-home", str(account)]
            return install_remote(host, text, arguments)
        if agents_file is not None:
            target = agents_file
        elif account is None:
            target = Path.home() / ".codex" / "AGENTS.md"
        else:
            home = account.expanduser().resolve()
            target = (home / "AGENTS.md").resolve()
            if not target.is_relative_to(home):
                raise ValueError(f"AGENTS.md is outside the selected home: {target}")
        changed = install_agents(target, text)
    except (OSError, ValueError) as error:
        print(f"install_codex_agents.py: {error}", file=sys.stderr)
        return 1
    print(f"{'Installed' if changed else 'Unchanged'} messaging block in {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
