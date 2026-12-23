"""Compare the ticket readers against the same rule files."""

from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import cast, final, override
from unittest import mock

from scripts.style.ledger_test_support import LedgerTestCase
from scripts.style import style_admin, style_ledger
from scripts.style import _rule_request, rules, style_config, style_reader, style_rules


@final
@unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
class RuleComparisons(unittest.TestCase):
    root: Path = Path()

    @override
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _ = self.enterContext(mock.patch.object(_rule_request, "_history_reader", None))
        _ = self.enterContext(mock.patch.object(_rule_request, "_history_lifetime", self.enterContext(contextlib.ExitStack())))
        _ = self.enterContext(mock.patch.object(style_reader, "reader_binary",
                                                return_value=Path(os.environ["STYLE_TEST_FINDING_BINARY"])))

    def catalog(self, repo: Path | None) -> tuple[rules.Rule, ...]:
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON):
            expected = rules.load_rules(repo)
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST):
            self.assertEqual(rules.load_rules(repo), expected)
        return expected

    def test_real_global_catalog(self) -> None:
        if not style_rules.NATE_STYLE_DIR.is_dir():
            self.skipTest(f"Missing rule folder {style_rules.NATE_STYLE_DIR}")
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
                + "candidates:\n  kind: regex\n  surface: partial\n  uncovered: other\n  globs: [a, b]\n"
                + "  pattern: 'one''s'\n---\n# Body\n")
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

    def test_units_and_focus(self) -> None:
        folder = self.root / "docs/style"
        folder.mkdir(parents=True)
        first = folder / "first.md"
        second = folder / "second.md"
        _ = second.write_text("No heading\n")
        _ = self.enterContext(mock.patch.object(style_rules, "list_style_files", return_value=[first, second]))
        for tags in ("tags: [non-negotiable, 'a, b']", "tags:\n  - non-negotiable\n  - 'a, b'", "tags: plain"):
            _ = first.write_text(
                f"---\n{tags}\nsee_also: ['[[second]]', \"[[second]]\", '[[missing]]']\n"
                + "pre_filter: 'one''s'\ncandidates:\n  kind: regex\n  paths: [one, two]\n---\n## First\n")
            results: list[tuple[style_rules.RuleFrontmatter, str, str, list[style_rules.Unit]]] = []
            for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
                with mock.patch.object(style_config, "ticket_source", return_value=source):
                    results.append((style_rules.parse_frontmatter(first), style_rules.extract_title(first),
                                    style_rules.read_pre_filter(first), style_rules.focused_units(
                                        self.root, ["first", "first.md", "docs/style/first.md", str(second)])))
                    with self.assertRaisesRegex(SystemExit, "Could not resolve guideline: missing"):
                        _ = style_rules.resolve_focus_targets(["missing"], self.root)
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[1][-1][0].see_also_guideline_ids, ("docs/style/second.md",))

    def history_fixture(self) -> tuple[rules.Rule, list[str]]:
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.root))
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        path = self.root / "rust/names.md"
        path.parent.mkdir()
        pins: list[str] = []
        for extra in ("", "tags: [one]\n", "input_scope: file\n"):
            content = f"---\ntier: C\nfamily: names\n{extra}---\n# Old\n"
            pins.append(subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                                       text=True, input=content, capture_output=True, check=True).stdout.strip())
        _ = path.write_text("---\ntier: C\nfamily: names\n---\n# New\n")
        current, = self.catalog(None)
        return current, pins

    def test_history_reader_restarts_after_exit(self) -> None:
        current, pins = self.history_fixture()
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST):
            identity = rules.historical_judgment_identity(pins[0], current)
            self.assertTrue(identity)
            reader = cast(subprocess.Popen[str], getattr(_rule_request, "_history_reader"))
            assert reader.stdin is not None
            reader.stdin.close()
            self.assertEqual(reader.wait(), 0)
            self.assertEqual(rules.historical_judgment_identity(pins[1], current), identity)
            self.assertIsNot(cast(object, getattr(_rule_request, "_history_reader")), reader)

    def test_known_pins_share_one_request(self) -> None:
        current, pins = self.history_fixture()
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON):
            expected = {pin: rules.historical_judgment_identity(pin, current) for pin in pins}
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(_rule_request, "read", wraps=_rule_request.read) as requests):
            self.assertEqual(rules.historical_identities(set(pins), current), expected)
            self.assertEqual(requests.call_count, 1)

    def test_history_process_count(self) -> None:
        current, pins = self.history_fixture()
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts):
            self.assertTrue(rules.judged_text_unchanged(current.blob, current))
            self.assertEqual(rules.historical_judgment_identity(current.blob, current), current.judgment_identity)
            self.assertEqual(starts.call_count, 0)
            for _ in range(50):
                self.assertTrue(rules.judged_text_unchanged(pins[0], current, compared_blob=pins[1]))
                self.assertTrue(rules.historical_judgment_identity(pins[1], current))
            self.assertLessEqual(starts.call_count, 2)
            self.assertGreater(starts.call_count, 0)
            _ = (self.root / ".git").rename(self.root / "previous")
        _ = subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST):
            self.assertFalse(rules.judged_text_unchanged(pins[0], current, compared_blob=pins[1]))

    def test_distinct_historical_pins_share_validation_across_reads(self) -> None:
        current, pins = self.history_fixture()
        for index in range(50 - len(pins)):
            content = f"---\ntier: C\nfamily: names\ntags: [tag{index}]\n---\n# Old\n"
            pins.append(subprocess.run(["git", "-C", str(self.root), "hash-object", "-w", "--stdin"],
                                       text=True, input=content, capture_output=True, check=True).stdout.strip())
        with mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.PYTHON):
            expected = [rules.historical_judgment_identity(pin, current) for pin in pins]
        self.assertTrue(all(expected))
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts):
            for _ in range(2):
                self.assertEqual([rules.historical_judgment_identity(pin, current) for pin in pins], expected)
            self.assertEqual(len(set(pins)), 50)
            self.assertEqual(starts.call_count, 1)

    def test_history(self) -> None:
        current, pins = self.history_fixture()
        results: list[tuple[list[str], list[bool]]] = []
        for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
            with mock.patch.object(style_config, "ticket_source", return_value=source):
                results.append(([rules.historical_judgment_identity(pin, current) for pin in pins],
                                [rules.judged_text_unchanged(pins[0], current, compared_blob=pin)
                                 for pin in [*pins, current.blob, "invalid"]]))
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1][1], [True, True, False, False, False])

    def test_malformed_quotes(self) -> None:
        path = self.root / "quoted.md"
        for value in (r'"🦀\u00"', r'"λ\uXY12"', r'"中\x"', "'unclosed", '"unclosed', "'closed' tail", r'"é\q"', r'"bad\u12z4"', '"raw\ttab"',
                      "['one', 'two]", '["bad" tail]', '"trailing\\"'):
            with self.subTest(value=value):
                _ = path.write_text(f"---\npre_filter: {value}\n---\n")
                messages: list[str] = []
                for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
                    with (mock.patch.object(style_config, "ticket_source", return_value=source),
                          self.assertRaises(ValueError) as error):
                        _ = style_rules.parse_frontmatter(path)
                    messages.append(str(error.exception))
                self.assertEqual(messages[0], messages[1])

    def test_catalog_supplies_all_rule_metadata_in_one_request(self) -> None:
        _ = self.enterContext(mock.patch.object(style_rules, "NATE_STYLE_DIR", self.root))
        folder = self.root / "rust"
        folder.mkdir()
        for tool in ("clippy", "rustfmt", "mend"):
            _ = (folder / f"{tool}.md").write_bytes(
                f"---\r\ntier: A\r\nmechanism: {tool}\r\npre_filter: {tool}\r\n---\r\n# {tool}\r\n".encode())
        with (mock.patch.object(style_config, "ticket_source", return_value=style_config.ReaderSource.RUST),
              mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts):
            catalog = rules.load_rules(None)
            self.assertEqual(len(catalog), 3)
            for rule in catalog:
                self.assertEqual(style_rules.parse_frontmatter(rule.path)["mechanism"], [rule.name])
                self.assertEqual(style_rules.extract_title(rule.path), rule.name)
                self.assertEqual(style_rules.read_pre_filter(rule.path), rule.name)
            self.assertEqual(starts.call_count, 1)
            changed = catalog[0].path
            _ = changed.write_text("---\npre_filter: [invalid]\n---\n# Edited\n")
            self.assertEqual(style_rules.extract_title(changed), "Edited")
            self.assertEqual(style_rules.parse_frontmatter(changed)["pre_filter"], ["invalid"])
            with self.assertRaisesRegex(ValueError, "pre_filter must be a scalar"):
                _ = style_rules.read_pre_filter(changed)
            self.assertEqual(starts.call_count, 2)


@final
@unittest.skipUnless(os.environ.get("STYLE_TEST_FINDING_BINARY"), "requires the verified cargo-style binary")
class RuleAdminComparisons(LedgerTestCase):
    def compare_change(self, *, delete: bool = False, conflict: bool = False) -> None:
        outputs: list[tuple[str, dict[Path, bytes]]] = []
        original = (self.rule_dir / "old.md").read_text() if delete else "[[old]]\n"
        for source in (style_config.ReaderSource.PYTHON, style_config.ReaderSource.RUST):
            root = self.rule_dir.parent if delete else self.root / source.value
            directory = root / "rust"
            history = root / ".history"
            directory.mkdir(parents=True, exist_ok=True)
            history.mkdir(exist_ok=True)
            _ = (directory / "old.md").write_text(original)
            _ = (directory / "related.md").write_text(
                '---\nsee_also:\n  - "[[old|near]]"\n  - "[[other]]"\n---\n[[old]] [[old|alias]]\n')
            if conflict:
                _ = (directory / "new.md").write_text("original")
            _ = (history / "run.jsonl").write_text(
                '{"reviewed_units":[{"guideline_id":"rust/old.md"}]}\n'
                + '{"reviewed_units":[{"guideline_id":"rust/other.md"},{"guideline_id":"rust/old.md"}]}\n')
            out = io.StringIO()
            with (mock.patch.object(style_config, "ticket_source", return_value=source),
                  mock.patch.object(style_reader, "reader_binary", return_value=Path(os.environ["STYLE_TEST_FINDING_BINARY"])),
                  mock.patch.object(style_admin, "NATE_STYLE_DIR", root),
                  mock.patch.object(style_admin, "RUST_STYLE_DIR", directory),
                  mock.patch.object(style_admin, "HISTORY_DIR", history),
                  contextlib.redirect_stdout(out)):
                if conflict:
                    with self.assertRaisesRegex(SystemExit, "Target style file already exists") as error:
                        style_admin.run_rename("old", "new")
                    print(error.exception)
                elif delete:
                    style_admin.run_delete("old")
                    style_admin.run_delete("old")
                else:
                    style_admin.run_rename("old", "new")
                    style_admin.run_rename("old", "new")
            outputs.append((out.getvalue(), {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}))
        self.assertEqual(outputs[0], outputs[1])

    def test_rename_links(self) -> None:
        self.compare_change()

    def test_existing_target(self) -> None:
        self.compare_change(conflict=True)

    def test_delete_with_open_finding(self) -> None:
        rule = self.rule("old")
        ledger = self.ledger()
        finding = ledger.hold(rule, self.sources[0], 1, "fn old() {}", "rename", "old", "new", self.blob(rule), "36001")
        self.compare_change(delete=True)
        self.assertIn(finding, ledger.held_findings(style_ledger.AllHeldFindings()))
