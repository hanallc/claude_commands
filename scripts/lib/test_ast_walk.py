"""Check the order and identity of the nodes in the source scans."""

import ast
from pathlib import Path
import unittest

from scripts.lib.ast_walk import walk_nodes


class AstWalkTests(unittest.TestCase):
    def test_walk_matches_python(self) -> None:
        scripts = Path(__file__).resolve().parents[1]
        cases = {
            "empty": "",
            "nested": """@decorate(flag=True)
def outer[T](value: T) -> T:
    def inner():
        return f"{value!r:>{width}}"
    return value
""",
            "match": """match item:
    case {"key": [first, *rest]} if first:
        result = {**options, "first": first}
    case _:
        pass
""",
        }
        for name in ("lib/test_source_scans.py", "lib/live_state_tests.py", "copies/copy_guard.py"):
            cases[name] = (scripts / name).read_text(encoding="utf-8")
        for name, source in cases.items():
            with self.subTest(name=name):
                tree = ast.parse(source, filename=name)
                expected = list(ast.walk(tree))
                actual = walk_nodes(tree)
                self.assertEqual(len(actual), len(expected))
                for node, reference in zip(actual, expected, strict=True):
                    self.assertIs(node, reference)
