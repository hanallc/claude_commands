"""Check copy policy in scans of the repository's own scripts."""
from __future__ import annotations

import ast
from collections.abc import Collection
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest

from scripts.copies import copy_guard


TRANSITIONAL = frozenset({"mac_test/offload.py", "production/mac_run.sh", "direct/verify.sh"})


def scans_copies(path: Path, relative: str, allow_list: Collection[str]) -> bool:
    if path.suffix not in {".py", ".sh", ".md"} or copy_guard._fixture(path):  # pyright: ignore[reportPrivateUsage]
        return False
    return relative not in allow_list or relative in TRANSITIONAL


def copy_findings(path: Path, source: str, tree: ast.Module | None) -> list[copy_guard.TreeCreation]:
    """Apply the same policy as scan_scripts to one file in the shared pass."""
    if path.suffix == ".py":
        if tree is None:
            try:
                tree = ast.parse(source)
            except SyntaxError as error:
                return [copy_guard.TreeCreation(path, error.lineno or 1, "cannot parse script")]
        return copy_guard.PythonPolicy(path).scan(tree)
    commands = copy_guard.markdown_commands(source) if path.suffix == ".md" else [(1, source)]
    found: list[copy_guard.TreeCreation] = []
    for line, command in commands:
        operation = copy_guard._first_operation(command, path.parent, static=True)  # pyright: ignore[reportPrivateUsage]
        if not operation:
            continue
        if path.suffix == ".sh":
            pattern = (r"\bgit\b.*\bworktree\s+add\b" if operation == "git worktree add" else
                       r"\bgit\b.*\bclone\b" if operation == "git clone" else
                       rf"\b{re.escape(operation.split()[0])}\b")
            line = next((number for number, text in enumerate(source.splitlines(), 1)
                         if not text.lstrip().startswith("#") and re.search(pattern, text)), 1)
        found.append(copy_guard.TreeCreation(path, line, operation))
    return found


class CopyGuardTests(unittest.TestCase):
    def test_shared_scan_matches_the_copy_guard(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            allowed = {"original.sh": "Original checkout"}
            found: list[copy_guard.TreeCreation] = []
            for name, source in (
                ("script.py", "import subprocess\nsubprocess.run(['git', 'clone', repo])"),
                ("broken.py", "pass\nif"),
                ("script.sh", "# git clone\ngit clone repo"),
                ("guide.md", "Example\n```sh\ngit worktree add copy\n```"),
                ("test_sample.sh", "git clone repo"),
                ("original.sh", "git clone repo"),
            ):
                path = root / name
                _ = path.write_text(source, encoding="utf-8")
                if scans_copies(path, name, allowed):
                    tree = ast.parse(source) if name == "script.py" else None
                    found.extend(copy_findings(path, source, tree))
            self.assertCountEqual(found, copy_guard.scan_scripts(root, allow_list=allowed))
            for name in TRANSITIONAL:
                self.assertTrue(scans_copies(root / name, name, TRANSITIONAL))


if __name__ == "__main__":
    _ = unittest.main()
