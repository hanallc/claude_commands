"""Check that a path is at or below a root without building each parent of the path."""
from __future__ import annotations

from pathlib import PurePath


def path_within(path: PurePath, root: PurePath) -> bool:
    """Give the result of path.is_relative_to(root) for two paths of the same flavour.

    is_relative_to makes one path object for each parent of the path. The admission service and the shared
    state guard check paths on each pass, so this compares the parts of the two paths instead.
    """
    # The anchor check keeps "." from matching an absolute path: its parts are empty.
    parts = root.parts
    return path.anchor == root.anchor and path.parts[:len(parts)] == parts
