"""Check that production scripts get checkout facts from Git."""
from __future__ import annotations

import re
import unittest
from pathlib import Path


class ProductionCheckoutSourcesTests(unittest.TestCase):
    def test_scripts_do_not_read_retired_production_checkout_fields(self) -> None:
        root = Path(__file__).resolve().parents[1]
        names = r"Repository|Merge branch|Showrunner checkout"
        references = re.compile(rf"""(['"])(?:{names})\1|(?:\\?\*){{2}}(?:{names}):(?:\\?\*){{2}}""")
        allowed = {
            "production/production_doc.py": {
                'prefixes = ("- **Repository:**", "- **Merge branch:**", "- **Showrunner checkout:**")',
            },
            "review_links/machines_page.py": {"headings = ('Repository',"},
        }
        failures: list[str] = []
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if {"test", "tests", "fixtures", "__pycache__"}.intersection(relative.parts):
                continue
            if "test" in path.stem.split("_") or not path.is_file():
                continue
            if path.suffix not in {"", ".py", ".sh", ".zsh", ".rs", ".js", ".ts"}:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                if references.search(line) and line.strip() not in allowed.get(relative.as_posix(), set()):
                    failures.append(f"{relative}:{number}: {line.strip()}")
        self.assertEqual(failures, [])
