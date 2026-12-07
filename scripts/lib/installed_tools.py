"""Find an installed tool when the caller's PATH leaves out the user and system profiles.

A system unit runs with a short PATH of store folders only. The tools of a login shell stay in
the profile folders, so a lookup tries them after PATH.
"""
from __future__ import annotations

import os
import pwd
import shutil
from pathlib import Path


def profile_tool_paths(name: str) -> tuple[Path, ...]:
    """Return the profile places of a tool, in the order a login shell reads them."""
    user = os.environ.get("USER") or pwd.getpwuid(os.getuid()).pw_name
    return (Path.home() / ".local/bin" / name, Path("/etc/profiles/per-user") / user / "bin" / name,
            Path("/run/current-system/sw/bin") / name)


def installed_tool(name: str) -> Path | None:
    """Return the tool on PATH, or else the first executable profile place, or None."""
    if on_path := shutil.which(name):
        return Path(on_path)
    return next((path for path in profile_tool_paths(name) if path.is_file() and os.access(path, os.X_OK)), None)
