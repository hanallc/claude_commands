"""The ranking and skill sync tools name no system temporary folder for their files."""
from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
TEMPORARY_FOLDER = re.compile(r"/tmp\b|\bTMPDIR\b|\bgettempdir")


def tool_files() -> Iterator[Path]:
    """Give the programs and the service files of the two tools."""
    for folder in ("scripts/prioritize", "scripts/claude_to_codex"):
        for path in sorted((ROOT / folder).iterdir()):
            if path.suffix in (".py", ".sh", ".plist") and not path.name.startswith("test_"):
                yield path


class StateFolderTests(unittest.TestCase):
    def test_only_the_old_lock_is_in_the_system_temporary_folder(self) -> None:
        named = [(path.name, line) for path in (*tool_files(), ROOT / "commands/issue.md", ROOT / "commands/prioritize.md")
                 for line in path.read_text(encoding="utf-8").splitlines() if TEMPORARY_FOLDER.search(line)]
        self.assertEqual(named, [("writer_lock.py", 'OLD_LOCK_PATH = Path("/tmp/hanadocs-prioritize/writer.lock")')])

    def test_each_temporary_file_call_names_its_folder(self) -> None:
        calls = 0
        for path in tool_files():
            source = path.read_text(encoding="utf-8")
            if path.suffix == ".sh":
                for line in source.splitlines():
                    if "mktemp" in line:
                        calls += 1
                        self.assertRegex(line, r'\(mktemp (?:-d )?"\$\w+/', path.name)
            elif path.suffix == ".py":
                self.assertNotIn("from tempfile import", source, path.name)
                for node in ast.walk(ast.parse(source)):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                            and isinstance(node.func.value, ast.Name) and node.func.value.id == "tempfile"):
                        calls += 1
                        self.assertIn("dir", [keyword.arg for keyword in node.keywords], path.name)
        self.assertGreater(calls, 0)


if __name__ == "__main__":
    _ = unittest.main()
