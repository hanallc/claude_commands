"""Read the paths of a Codex `apply_patch` text."""
from __future__ import annotations

PATCH_PATH_HEADERS = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")


def patch_paths(patch: str) -> list[str]:
    """Every path an `apply_patch` text writes, deletes or moves to, in patch order."""
    found: list[str] = []
    for line in patch.splitlines():
        header = next((header for header in PATCH_PATH_HEADERS if line.startswith(header)), "")
        path = line.removeprefix(header).strip() if header else ""
        if path and path not in found:
            found.append(path)
    return found
