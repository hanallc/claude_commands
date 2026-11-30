#!/usr/bin/env python3
"""Record the prepared Claude folder or export a fallback TMPDIR for Bash."""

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


# The former root; tmp_sweep.py judges its entries until cutover.
ROOT = "/tmp/claude/session"


def temp_parent() -> Path:
    from scripts.lib import session_folder

    return session_folder.former_root()


def export_line(path: Path) -> str:
    return f"export TMPDIR={shlex.quote(str(path))}\n"


def main() -> int:
    from scripts.lib import build_folders, session_folder

    try:
        raw = cast(object, json.loads(sys.stdin.read()))
    except (ValueError, UnicodeDecodeError):
        return 0
    fields = cast(dict[str, object], raw) if isinstance(raw, dict) else {}
    session_id = fields.get("session_id")
    env_file = os.environ.get("CLAUDE_ENV_FILE")
    if not isinstance(session_id, str) or not session_folder.SESSION_ID.fullmatch(session_id):
        return 0
    try:
        if os.environ.get(session_folder.FOLDER_ENV):
            session_folder.record_session_start(session_id)
            return 0
        if fields.get("source", "startup") in ("startup", "resume"):
            reason = ("Claude started while the session root was unavailable" if session_folder.session_root() is None
                      else "Claude started without a session folder in TMPDIR")
            print(f"session temp root: {reason}", file=sys.stderr)
        if not env_file:
            return 0
        path = build_folders.create_build_folder(
            build_folders.StableOwnerFolder(
                session_id, build_folders.ExplicitBuildParent(session_folder.former_root()), mode=0o700))
        line = export_line(path)
        env = Path(env_file)
        if line not in (env.read_text(encoding="utf-8") if env.exists() else ""):
            with env.open("a", encoding="utf-8") as handle:
                _ = handle.write(line)
    except (OSError, ValueError) as error:
        print(f"session temp root: {error}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
