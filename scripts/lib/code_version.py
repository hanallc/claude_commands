"""Track the installed sources of a running Python service."""
from __future__ import annotations

import hashlib
import sys
from collections.abc import Iterable
from pathlib import Path

__all__ = ["loaded_source_paths", "source_version", "changed_since"]


def loaded_source_paths(source_root: Path) -> tuple[str, ...]:
    """List the loaded Python sources under the resolved root."""
    root = source_root.resolve()
    paths: set[str] = set()
    for module in tuple(sys.modules.values()):
        source: object = getattr(module, "__file__", None)
        if isinstance(source, str) and source.endswith(".py"):
            path = Path(source).resolve()
            if path.is_relative_to(root):
                paths.add(path.relative_to(root).as_posix())
    return tuple(sorted(paths))


def source_version(root: Path, paths: Iterable[str]) -> str:
    """Hash the paths and their bytes in order. Return empty if a read fails."""
    digest = hashlib.sha256()
    for relative in paths:
        try:
            content = (root / relative).read_bytes()
        except OSError:
            return ""
        digest.update(relative.encode() + b"\0" + content + b"\0")
    return digest.hexdigest()


def changed_since(root: Path, paths: Iterable[str], started_at_ns: int) -> bool:
    """Check for a newer source or a failed stat."""
    try:
        return any((root / relative).stat().st_mtime_ns > started_at_ns for relative in paths)
    except OSError:
        return True
