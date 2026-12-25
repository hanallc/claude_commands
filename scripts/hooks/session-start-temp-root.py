#!/usr/bin/env python3
"""Record the prepared session folder, or give a folder to a Claude session that started without one."""

from __future__ import annotations
try:
    with open(__file__[:__file__.rfind("/") + 1] + "../lib/package_root.py") as _package_root: exec(_package_root.read(), {"__file__": _package_root.name})
except FileNotFoundError:
    pass

import json
import os
import shlex
import sys
from pathlib import Path
from typing import cast


def export(path: Path, variables: dict[str, str]) -> None:
    """Add each export that is not in effect to the file that Claude Code loads before each Bash command."""
    present = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    with path.open("a", encoding="utf-8") as handle:
        for name, value in variables.items():
            line = f"export {name}={shlex.quote(value)}"
            # The last export of a name is in effect.
            if next((old for old in reversed(present) if old.startswith(f"export {name}=")), "") != line:
                _ = handle.write(f"{line}\n")


def tell(error: Exception) -> None:
    """Show the fault to the person (systemMessage) and to the agent (additionalContext)."""
    text = f"This session has no folder for its temporary files: {' '.join(str(error).splitlines())}."
    print(json.dumps({"systemMessage": text, "hookSpecificOutput": {
        "hookEventName": "SessionStart", "additionalContext": text}}))


def main() -> int:
    from scripts.lib import session_folder

    if session_folder.HELPER_ENV in os.environ:
        return 0
    try:
        raw = cast(object, json.loads(sys.stdin.read()))
    except (ValueError, UnicodeDecodeError):
        return 0
    fields = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    session_id, cwd = fields.get("session_id"), fields.get("cwd")
    if not isinstance(session_id, str) or not session_folder.SESSION_ID.fullmatch(session_id):
        return 0
    if os.environ.get(session_folder.FOLDER_ENV):
        try:
            session_folder.record_session_start(session_id)
        except (OSError, ValueError) as error:
            print(f"session temp root: {error}", file=sys.stderr)
        return 0
    if fields.get("source", "startup") in ("startup", "resume"):
        print("session temp root: Claude started without a session folder in TMPDIR", file=sys.stderr)
    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if not env_file:
        return 0
    try:
        export(Path(env_file), session_folder.start_variables(session_id, cwd if isinstance(cwd, str) else os.getcwd()))
    except (OSError, ValueError) as error:
        tell(error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
