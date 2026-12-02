"""path_within gives the result of Path.is_relative_to."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import unittest

from scripts.lib.path_within import path_within

PATHS = ("/", "/a", "/a/b", "/a/bc", "/ab", "/a/b/c", "a", "a/b", "ab", ".", "b/a", "/a/./b", "a//b", "/a/b/")


class PathWithinTests(unittest.TestCase):
    def test_each_pair_matches_is_relative_to(self) -> None:
        for kind in (Path, PurePosixPath):
            for path in map(kind, PATHS):
                for root in map(kind, PATHS):
                    with self.subTest(path=str(path), root=str(root)):
                        self.assertEqual(path_within(path, root), path.is_relative_to(root))


if __name__ == "__main__":
    _ = unittest.main()
