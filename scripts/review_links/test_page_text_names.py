"""Test that page text names no fixed producer, so a producer rename keeps each page correct."""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

PAGES = Path(__file__).resolve().parent
# The producers. Page text reads producer names from staff. A producer rename lists this file to the renamed
# producer, which corrects its name here in its own commit.
PRODUCERS = ("bob", "brain", "dwight", "morty", "simone")
NAME = re.compile(r"(?<![\w-])(?:" + "|".join(PRODUCERS) + r")(?![\w-])", re.IGNORECASE)


def docstrings(tree: ast.Module) -> set[int]:
    """Return the ids of the docstring nodes, which are not page text."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def page_text_names(path: Path) -> list[str]:
    """List each text constant of a page module that names a producer."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skipped = docstrings(tree)
    return [f"{path.name}:{node.lineno}: {node.value!r}" for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skipped
            and re.search(r"\s", node.value) and NAME.search(node.value)]


class PageTextNameTests(unittest.TestCase):
    def test_no_page_text_names_a_fixed_producer(self) -> None:
        pages = sorted(path for path in PAGES.glob("*.py")
                       if not path.name.startswith("test_") and not path.name.endswith("_test_support.py"))
        self.assertTrue(pages)
        self.assertEqual([found for path in pages for found in page_text_names(path)], [])

    def test_the_check_finds_a_name_in_text_only(self) -> None:
        self.assertTrue(NAME.search("one List bug for brain."))
        self.assertIsNone(NAME.search("morty-answering"))
        self.assertIsNone(NAME.search("brainstorm"))


if __name__ == "__main__":
    _ = unittest.main()
