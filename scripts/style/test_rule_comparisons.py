"""Compare the ticket readers against the same rule files."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import final, override
from unittest import mock

from scripts.style import rules, style_config, style_reader, style_rules


@final
@unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
class RuleComparisons(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = self.enterContext(mock.patch.object(style_reader, "reader_binary",
                                                return_value=Path(os.environ["STYLE_TEST_FINDING_BINARY"])))

    def catalog(self, repo: Path | None) -> tuple[rules.Rule, ...]:
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON):
            expected = rules.load_rules(repo)
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST):
            self.assertEqual(rules.load_rules(repo), expected)
        return expected

    def test_real_global_catalog(self) -> None:
        self.assertTrue(self.catalog(None))

    def test_catalog_with_member_glob(self) -> None:
        global_root = self.root / "global"
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", global_root))
        (global_root / "rust").mkdir(parents=True)
        _ = (global_root / "rust/plain.md").write_text("# Plain\n")
        _ = (self.root / "Cargo.toml").write_text('[workspace]\nmembers=["lib/*"]\nexclude=["lib/ignored"]\n')
        for name in ("ignored", "member"):
            folder = self.root / "lib" / name
            folder.mkdir(parents=True)
            _ = (folder / "Cargo.toml").write_text(f'[package]\nname="{name}"\n')
        for directory in ("style", "member/style"):
            folder = self.root / "docs" / directory
            folder.mkdir(parents=True)
            _ = (folder / "names.md").write_text(
                "---\ntier: 'B'\nfamily: names\napproval: always\nmode: propose\npre_filter: hello\n"
                "candidates:\n  kind: regex\n  surface: partial\n  uncovered: other\n  globs: [a, b]\n"
                "  pattern: 'one''s'\n---\n# Body\n")
        self.assertEqual(len(self.catalog(self.root)), 3)
        ignored = self.root / "docs/ignored/style"
        ignored.mkdir(parents=True)
        _ = (ignored / "rule.md").write_text("# Rule\n")
        self.compare_invalid("no workspace member ignored")

    def compare_invalid(self, reason: str) -> None:
        messages: list[str] = []
        for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
            with (mock.patch.object(style_config, "ticket_source", return_value=source),
                  self.assertRaisesRegex(rules.RuleValidationError, reason) as error):
                _ = rules.load_rules(self.root)
            messages.append(str(error.exception))
        self.assertEqual(messages[0], messages[1])

    def test_invalid_rules(self) -> None:
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.root))
        directory = self.root / "docs/style"
        directory.mkdir(parents=True)
        for metadata, reason in (("tier: B", "family is required"), ("tier: invalid", "tier must"),
                                 ("tier: B\ntier: C", "duplicate frontmatter")):
            _ = (directory / "example.md").write_text(f"---\n{metadata}\n---\n")
            self.compare_invalid(reason)
